"""验证 academic-document-style Skill 通过现有 Skills 机制加载、渐进读取、刷新与只读边界。"""

from __future__ import annotations

import re
import shutil
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal, Sequence
from unittest.mock import patch

import pytest
from deepagents.middleware.skills import SkillsMiddleware
from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import BaseTool
from pydantic import Field

from app.agent.execution.contracts import (
    ChatPrincipal,
    PersistMessage,
    RunResult,
)
from app.agent.prompts.loader import load_prompt
from app.agent.roles.tutor import TutorAgent
from app.agent.sandbox import build_backend
from app.chat_records import blocks_text
from app.core.config import settings
from tests.test_file_writing import call, run_tools
from tests.token_support import stream_tutor, get_default_model_runtime

SERVER_ROOT = Path(__file__).resolve().parents[1]
PROMPTS_ROOT = SERVER_ROOT / "app" / "agent" / "prompts"
SKILL_NAME = "academic-document-style"
SKILL_PATH = f"/skills/{SKILL_NAME}/SKILL.md"
GUIDANCE = "生成或重新排版专业文档时，先读取 academic-document-style Skill"
REFERENCE_NAMES = ("general", "docx", "pdf", "xlsx", "pptx", "figures")
REFERENCE_READS = {
    "docx": (
        SKILL_PATH,
        f"/skills/{SKILL_NAME}/references/general.md",
        f"/skills/{SKILL_NAME}/references/docx.md",
    ),
    "word_figures": (
        SKILL_PATH,
        f"/skills/{SKILL_NAME}/references/general.md",
        f"/skills/{SKILL_NAME}/references/docx.md",
        f"/skills/{SKILL_NAME}/references/figures.md",
    ),
}
# 参考文件正文标题只应出现在按需读取的工具回执中，不能进入初始系统提示。
REFERENCE_HEADINGS = (
    "## 3. 默认页面与排版参数",
    "## 1. 原生可编辑结构",
    "# PDF 文档编写规范",
    "# Excel（XLSX）工作簿编写规范",
    "# PowerPoint（PPTX）学术与技术汇报规范",
    "# 图片、图表、SVG、公式与视觉布局规范",
)
REQUIRED_REFERENCE_TERMS = {
    "general": ("默认页面与排版参数", "字体规范", "配色与视觉风格", "分页与留白"),
    "docx": ("样式体系", "中西文字体", "脚注、附录与参考文献", "分页控制"),
    "pdf": ("字体嵌入", "目录与书签", "公式与代码", "输出与视觉检查"),
    "xlsx": ("工作簿结构", "公式与计算", "图表布局", "打印与页面布局"),
    "pptx": ("幻灯片页面", "默认字号", "图表与视觉表达", "颜色与可访问性"),
    "figures": ("SVG 使用规范", "交互图解与状态展示", "数学公式排版", "最终视觉检查"),
}
ProbeMode = Literal["conversation", "docx", "word_figures", "worker_delegation"]


class _SkillProbeModel(BaseChatModel):
    """以确定性工具调用驱动生产 Graph，捕获真实模型输入并记录读取路径。"""

    mode: ProbeMode = "conversation"
    captured: list[list[BaseMessage]] = Field(default_factory=list)
    requested_paths: list[str] = Field(default_factory=list)

    @property
    def _llm_type(self) -> str:
        """声明独立测试模型类型，避免与真实网关模型混淆。"""
        return "skill-probe"

    def bind_tools(self, tools: Sequence[BaseTool | dict[str, Any]], **kwargs: Any) -> BaseChatModel:
        """接受框架绑定工具但不打包 provider 请求，保留原生工具节点执行。"""
        return self

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        """按角色与已有工具回执生成下一步读取或最终回答。"""
        self.captured.append(list(messages))
        system = str(messages[0].content)
        replies = [message for message in messages if isinstance(message, ToolMessage)]
        calls: list[dict[str, Any]] = []
        content = ""

        # Worker 通过真实 task 子图运行，使用同一模型对象时不共享主代理的对话步骤。
        if "你是任务执行智能体" in system:
            if not replies:
                self.requested_paths.append(SKILL_PATH)
                calls = [{
                    "name": "read_file",
                    "args": {"file_path": SKILL_PATH, "limit": 500},
                    "id": "worker-read-skill",
                }]
            else:
                content = "Worker 已读取专业文档 Skill"
        elif self.mode == "worker_delegation":
            if not any(message.name == "task" for message in replies):
                calls = [{
                    "name": "task",
                    "args": {
                        "subagent_type": "worker",
                        "description": "读取 academic-document-style Skill 并返回确认",
                    },
                    "id": "task-skill",
                }]
            else:
                content = "主智能体已收到 Worker 回执"
        elif self.mode == "conversation":
            content = "普通对话无需加载技能正文"
        else:
            reads = REFERENCE_READS[self.mode]
            if len(replies) < len(reads):
                path = reads[len(replies)]
                self.requested_paths.append(path)
                calls = [{
                    "name": "read_file",
                    "args": {"file_path": path, "limit": 500},
                    "id": f"read-reference-{len(replies)}",
                }]
            else:
                content = "文档任务已完成"

        message = AIMessage(
            content=content,
            tool_calls=calls,
            usage_metadata={"input_tokens": 10, "output_tokens": 2, "total_tokens": 12},
        )
        return ChatResult(generations=[ChatGeneration(message=message)])


async def _run_tutor(
    agent: TutorAgent,
    principal: ChatPrincipal,
    prompt: str,
) -> tuple[RunResult, list[PersistMessage]]:
    """消费真实生产 Graph 的流，返回终态与已持久化消息。"""
    result: RunResult | None = None
    persisted: list[PersistMessage] = []
    async for item in stream_tutor(agent,
        [HumanMessage(content=prompt)],
        principal=principal,
        runtime=get_default_model_runtime(),
        reasoning="off",
    ):
        if isinstance(item, RunResult):
            result = item
        elif isinstance(item, PersistMessage):
            persisted.append(item)
    assert result is not None and result.status == "completed"
    return result, persisted


def _write_skill(skills: Path, name: str, description: str) -> Path:
    """在临时技能目录写入最小合法 Skill，供刷新语义测试观察真实加载结果。"""
    skill = skills / name
    skill.mkdir(parents=True)
    path = skill / "SKILL.md"
    path.write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n# {name}\n正文。\n",
        encoding="utf-8",
    )
    return path


def test_academic_skill_structure_and_reference_links() -> None:
    """Skill 包含规范文档与编写/校验脚本，frontmatter 与引用链接完整且脚本文件非空。"""
    skill_dir = settings.skills_dir / SKILL_NAME
    expected_files = {
        "SKILL.md",
        *(f"references/{name}.md" for name in REFERENCE_NAMES),
        "scripts/check_layout.py",
        "scripts/docx_kit.cjs",
        "scripts/image_dimensions.cjs",
        "scripts/pdf_kit.py",
        "scripts/pptx_kit.cjs",
        "scripts/xlsx_kit.py",
    }
    actual_files = {
        path.relative_to(skill_dir).as_posix()
        for path in skill_dir.rglob("*")
        if path.is_file()
    }
    assert actual_files == expected_files
    assert all(
        path.suffix in {".md", ".py", ".cjs"}
        for path in skill_dir.rglob("*")
        if path.is_file()
    )
    assert all(
        path.read_text(encoding="utf-8").strip()
        for path in skill_dir.rglob("*")
        if path.is_file()
    )

    bodies = {
        path.relative_to(skill_dir).as_posix(): path.read_text(encoding="utf-8")
        for path in skill_dir.rglob("*.md")
    }
    assert all(body.strip() for body in bodies.values())
    skill_body = bodies["SKILL.md"]
    assert skill_body.startswith("---\n")
    frontmatter = skill_body.split("---", 2)[1]
    assert re.search(rf"^name:\s*{re.escape(SKILL_NAME)}$", frontmatter, re.MULTILINE)
    assert re.search(r"^description:\s*\S+", frontmatter, re.MULTILINE)
    assert skill_dir.name == SKILL_NAME

    links = set(re.findall(r"\]\((references/[^)]+)\)", skill_body))
    assert links == {f"references/{name}.md" for name in REFERENCE_NAMES}
    assert all((skill_dir / link).is_file() for link in links)
    for name in REFERENCE_NAMES:
        body = bodies[f"references/{name}.md"]
        for term in REQUIRED_REFERENCE_TERMS[name]:
            assert term in body, (name, term)
    siblings = [path.name for path in settings.skills_dir.iterdir() if path.is_dir()]
    assert siblings.count(SKILL_NAME) == 1
    assert all(name != SKILL_NAME for name in ("docx", "pdf", "xlsx", "pptx"))


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["tutor", "worker", "explorer"])
async def test_real_skill_middleware_discovers_custom_skill_for_each_role(
    tmp_path: Path, role: Literal["tutor", "worker", "explorer"],
) -> None:
    """三角色通过真实 /skills/ 只读挂载发现自定义与官方技能，且不自动读取参考正文。"""
    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    backend = build_backend(principal, skills_dir=settings.skills_dir, shell_timeout=2, role=role)
    middleware = SkillsMiddleware(
        backend=backend,
        sources=["/skills/"],
        system_prompt=load_prompt("middleware/skills").body,
    )
    # before_agent 只依赖 backend 与 state；runtime/config 参数在此加载阶段不使用。
    update = await middleware.abefore_agent({}, None, None)  # type: ignore[arg-type]
    assert update is not None
    assert update["skills_load_errors"] == []
    skills = {item["name"]: item for item in update["skills_metadata"]}
    assert {SKILL_NAME, "docx", "pdf", "xlsx", "pptx"} <= skills.keys()
    custom = skills[SKILL_NAME]
    assert custom["path"] == SKILL_PATH
    assert custom["description"]
    assert all(item["path"].endswith("/SKILL.md") for item in skills.values())
    assert await middleware.abefore_agent(
        {"skills_metadata": update["skills_metadata"]}, None, None,  # type: ignore[arg-type]
    ) is None


def test_document_skill_guidance_only_in_unified_system_prompt() -> None:
    """文档 Skill 指导只在唯一共享系统提示出现，动态技能模板不复制规则。"""
    counts = {
        path.relative_to(PROMPTS_ROOT).as_posix(): path.read_text(encoding="utf-8").count(GUIDANCE)
        for path in sorted(PROMPTS_ROOT.rglob("*.md"))
    }
    assert counts["system.md"] == 1
    assert counts["middleware/skills.md"] == 0
    assert sum(counts.values()) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["docx", "word_figures"])
async def test_tutor_progressively_reads_only_task_relevant_references(
    tmp_path: Path, mode: Literal["docx", "word_figures"],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实 Tutor 图按需读取 Skill、通用与目标格式参考，图表任务额外读取 figures。"""
    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    model = _SkillProbeModel(mode=mode)
    monkeypatch.setattr("app.agent.roles.tutor.create_model", lambda *_args, **_kwargs: model)
    agent = TutorAgent(cfg=replace(settings, skills_dir=settings.skills_dir))
    _, persisted = await _run_tutor(agent, principal, "生成专业 Word 学习资料")

    assert model.requested_paths == list(REFERENCE_READS[mode])
    initial_system = str(model.captured[0][0].content)
    assert f"**{SKILL_NAME}**" in initial_system
    assert initial_system.count(GUIDANCE) == 1
    for heading in REFERENCE_HEADINGS:
        assert heading not in initial_system
    tool_text = "\n".join(
        blocks_text(message.content_blocks) for message in persisted if message.role == "tool"
    )
    assert "将本 Skill 作为默认文档风格与排版指导" in tool_text
    assert "默认页面与排版参数" in tool_text
    assert "原生可编辑结构" in tool_text
    if mode == "word_figures":
        assert "图片、图表、SVG、公式与视觉布局规范" in tool_text
        assert "references/figures.md" in model.requested_paths[-1]


@pytest.mark.asyncio
async def test_ordinary_conversation_never_loads_skill_or_reference_content(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """普通对话初始系统提示只含技能元数据，不触发任何技能文件读取或参考正文注入。"""
    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    model = _SkillProbeModel(mode="conversation")
    monkeypatch.setattr("app.agent.roles.tutor.create_model", lambda *_args, **_kwargs: model)
    agent = TutorAgent(cfg=replace(settings, skills_dir=settings.skills_dir))
    _, persisted = await _run_tutor(agent, principal, "解释一下 goroutine 的调度")

    assert model.requested_paths == []
    assert len(model.captured) == 1
    assert all(message.role != "tool" for message in persisted)
    initial_system = str(model.captured[0][0].content)
    assert f"**{SKILL_NAME}**" in initial_system and initial_system.count(GUIDANCE) == 1
    assert "将本 Skill 作为默认文档风格与排版指导" not in initial_system
    for heading in REFERENCE_HEADINGS:
        assert heading not in initial_system


@pytest.mark.asyncio
async def test_worker_accesses_custom_skill_through_real_task_delegation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Tutor 经真实 task 委派 Worker，Worker 在生产子图中发现并读取同一自定义 Skill。"""
    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    model = _SkillProbeModel(mode="worker_delegation")
    monkeypatch.setattr("app.agent.roles.tutor.create_model", lambda *_args, **_kwargs: model)
    agent = TutorAgent(cfg=replace(settings, skills_dir=settings.skills_dir))
    _, persisted = await _run_tutor(agent, principal, "委派 Worker 确认专业文档 Skill")

    worker_requests = [
        messages for messages in model.captured
        if "你是任务执行智能体" in str(messages[0].content)
    ]
    assert worker_requests
    worker_system = str(worker_requests[0][0].content)
    assert f"**{SKILL_NAME}**" in worker_system and SKILL_PATH in worker_system
    worker_tool_messages = [
        message for messages in worker_requests for message in messages
        if isinstance(message, ToolMessage) and message.name == "read_file"
    ]
    assert worker_tool_messages
    assert "将本 Skill 作为默认文档风格与排版指导" in str(worker_tool_messages[0].content)
    assert model.requested_paths == [SKILL_PATH]
    assert any(
        message.role == "assistant" and blocks_text(message.content_blocks) == "主智能体已收到 Worker 回执"
        for message in persisted
    )


@pytest.mark.asyncio
async def test_existing_skill_source_refresh_semantics(tmp_path: Path) -> None:
    """同一状态缓存非空时跳过重载；新 Graph 或显式 skills_metadata=None 才读取新增技能。"""
    skills = tmp_path / "skills"
    skills.mkdir()
    _write_skill(skills, "alpha-skill", "初始技能。")
    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2, role="tutor")
    middleware = SkillsMiddleware(backend=backend, sources=["/skills/"])

    first = await middleware.abefore_agent({}, None, None)  # type: ignore[arg-type]
    assert first is not None
    assert [item["name"] for item in first["skills_metadata"]] == ["alpha-skill"]

    _write_skill(skills, "beta-skill", "后续新增技能。")
    skipped = await middleware.abefore_agent(
        {"skills_metadata": first["skills_metadata"]}, None, None,  # type: ignore[arg-type]
    )
    assert skipped is None
    refreshed = await middleware.abefore_agent(
        {"skills_metadata": None}, None, None,  # type: ignore[arg-type]
    )
    assert refreshed is not None
    assert {item["name"] for item in refreshed["skills_metadata"]} == {
        "alpha-skill", "beta-skill",
    }
    fresh_middleware = SkillsMiddleware(backend=backend, sources=["/skills/"])
    fresh = await fresh_middleware.abefore_agent({}, None, None)  # type: ignore[arg-type]
    assert fresh is not None
    assert {item["name"] for item in fresh["skills_metadata"]} == {
        "alpha-skill", "beta-skill",
    }


@pytest.mark.asyncio
async def test_custom_skill_is_readonly_on_skill_mount_and_shell(tmp_path: Path) -> None:
    """自定义 Skill 与官方资源共享只读边界：写入、编辑、删除、Shell 追加与符号链接逃逸均被拒绝。"""
    skills = tmp_path / "skills"
    source_skill = settings.skills_dir / SKILL_NAME
    copied_skill = skills / SKILL_NAME
    shutil.copytree(source_skill, copied_skill)
    original_skill = (source_skill / "SKILL.md").read_text(encoding="utf-8")
    original_docx = (source_skill / "references" / "docx.md").read_text(encoding="utf-8")
    outside = tmp_path / "outside-secret.md"
    outside.write_text("宿主机私有内容", encoding="utf-8")
    (copied_skill / "references" / "leak.md").symlink_to(outside)

    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    backend = build_backend(principal, skills_dir=skills, shell_timeout=5, role="tutor")
    shell_target = copied_skill / "SKILL.md"
    results = await run_tools(backend, [
        call("write_file", {"file_path": SKILL_PATH, "content": "篡改"}, "write-skill"),
        call("edit_file", {
            "file_path": SKILL_PATH, "old_string": "Academic Document Style", "new_string": "篡改",
        }, "edit-skill"),
        call("delete", {
            "file_path": f"/skills/{SKILL_NAME}/references/docx.md",
        }, "delete-skill"),
        call("read_file", {
            "file_path": f"/skills/{SKILL_NAME}/references/leak.md",
        }, "read-symlink"),
    ])
    assert [result.status for result in results] == ["error"] * 4
    shell = await backend.aexecute(f"printf x >> {shell_target}")
    assert shell.exit_code != 0 and "只读资源" in shell.output
    assert copied_skill.joinpath("SKILL.md").read_text(encoding="utf-8") == original_skill
    assert copied_skill.joinpath("references/docx.md").read_text(encoding="utf-8") == original_docx
    assert outside.read_text(encoding="utf-8") == "宿主机私有内容"


def test_removed_font_config_and_delivery_gate_do_not_reappear() -> None:
    """字体配置、运行时别名和交付产物检测器已移除，仅 Tutor 保留主模型调用上限。"""
    assert not hasattr(settings, "fonts")
    assert not (SERVER_ROOT / "app" / "agent" / "execution" / "artifacts.py").exists()
    config_source = (SERVER_ROOT / "app" / "core" / "config.py").read_text(encoding="utf-8")
    sandbox_source = (SERVER_ROOT / "app" / "agent" / "sandbox.py").read_text(encoding="utf-8")
    tutor_source = (SERVER_ROOT / "app" / "agent" / "roles" / "tutor.py").read_text(encoding="utf-8")
    assert "FontSettings" not in config_source and "font_aliases" not in config_source
    assert "font_aliases" not in sandbox_source
    assert "verify_delivery_artifacts" not in tutor_source
    assert "ModelCallLimitMiddleware" in tutor_source
    for role in ("worker", "explorer"):
        source = (SERVER_ROOT / "app" / "agent" / "roles" / f"{role}.py").read_text(encoding="utf-8")
        assert "ModelCallLimitMiddleware" not in source
