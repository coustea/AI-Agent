"""统一 Prompt 加载与静/动态 XML 构建器单元测试。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

import app.core.config as config_mod
from tests.token_support import stream_tutor, get_default_model_runtime
from app.agent.roles.tutor import TutorAgent
from deepagents.middleware.filesystem import EXECUTE_TOOL_DESCRIPTION
from app.agent.prompts.loader import build_system_prompt, build_xml_block, join_blocks, load_prompt
from app.agent.execution.contracts import ChatPrincipal
from app.agent.sandbox import build_backend


def test_xml_block_and_compose_blocks() -> None:
    """验证 XML 块属性安全转义、正文原样保留及空正文自闭合契约。"""
    empty_tag = build_xml_block(
        "attachment_history",
        name='a"b\nc.pdf',
        kind="pdf",
        status="original_missing",
        ignored=None,
    )
    assert (
        empty_tag
        == '<attachment_history name="a&quot;b c.pdf" kind="pdf" status="original_missing" />'
    )

    code_body = "if a < b && c > 0:\n    print('ok')"
    filled = build_xml_block("attachment", code_body, name="demo.py")
    assert filled == f'<attachment name="demo.py">\n{code_body}\n</attachment>'

    composed = join_blocks("  ", filled, "", empty_tag)
    assert composed == f"{filled}\n\n{empty_tag}"

    assert build_xml_block("value", " \n ", zero=0, disabled=False, empty="", blank="\n") == (
        '<value zero="0" disabled="False" blank="" />'
    )
    assert build_xml_block("value", " \n保留 <代码> & 正文\n ", name="\n甲\r\n乙 & 丙\n") == (
        '<value name="甲 乙 &amp; 丙">\n保留 <代码> & 正文\n</value>'
    )


def test_loader_parses_crlf_frontmatter(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """模板加载兼容 CRLF 换行的 frontmatter 分隔符。"""
    from app.agent.prompts import loader as loader_module

    (tmp_path / "sample.md").write_bytes(
        "---\r\nname: sample\r\ndescription: 说明\r\n---\r\n\r\n正文\r\n".encode("utf-8")
    )
    monkeypatch.setattr(loader_module, "_PROMPTS_DIR", tmp_path)
    loader_module.load_prompt.cache_clear()
    try:
        prompt = loader_module.load_prompt("sample")
    finally:
        loader_module.load_prompt.cache_clear()
    assert prompt.name == "sample"
    assert prompt.description == "说明"
    assert prompt.body == "正文"


def test_static_prompt_loading_and_agent_environment() -> None:
    """校验单主 Agent 系统提示、共享规则唯一性与外部模板边界。"""
    for name in ("middleware/todo", "middleware/skills", "profile/extract"):
        prompt = load_prompt(name)
        assert prompt.name == Path(name).name and prompt.description
        assert "<identity>" not in prompt.body
    for name in (
        "middleware/subagent", "roles/tutor", "roles/explorer", "roles/worker",
        "workspace", "local_shell", "middleware/memory",
    ):
        with pytest.raises(FileNotFoundError):
            load_prompt(name)
    tutor = build_system_prompt()
    assert "同一次模型响应" in tutor and "并行委派" not in tutor
    assert "禁止调用任何工具" not in tutor and "<identity>" not in tutor
    assert "`write_todos`" in tutor and "`task`" not in tutor
    assert "验收条件" in tutor and "子智能体" not in tutor
    assert "`write_file` 写入完整内容" in tutor and "1000" not in tutor
    assert "当前会话工作目录内完整的任务执行权限" in tutor and "不可覆盖的安全规则" in tutor
    assert "不要为文档技能新建虚拟环境" in tutor and "/skills/<skill>/" in tutor
    assert "使用对应官方 Skill 的检查方法与现有工具验证交付物" in tutor
    assert "不因可选配色、审美建议无限重渲染打磨" in tutor
    assert "academic-document-style" in tutor
    assert "不得通过脚本、程序、符号链接、路径穿越、子进程、MCP、Skills、外部服务或其他方式间接突破权限边界" in tutor
    assert "不要在任务开始前" in tutor and "错误区分" in tutor
    assert "PATH` 首位是后端项目 Python 环境的 `bin`" in tutor
    assert "不要先创建 `.venv` 或重复 `pip install`" in tutor
    assert "Permission denied" in tutor and "Command not found" in tutor
    assert "1000" not in tutor
    assert "主技能单选" in tutor and "禁止同时加载路由重叠的技能" in tutor
    assert "不要在任务开始前预检" in tutor
    assert "续" in tutor and "已有产物" in tutor
    assert "无需用户说明路径" in tutor and "output/" in tutor
    assert "Explorer" not in tutor and "Worker" not in tutor and "Tutor" not in tutor
    diagram_dir = config_mod.settings.skills_dir / "modern-diagram"
    diagram_skill = (diagram_dir / "SKILL.md").read_text(encoding="utf-8")
    assert "svg_diagrams.md" in diagram_skill and "html_diagrams.md" not in diagram_skill
    assert "interactive_simulators.md" in diagram_skill
    assert "不用于 PDF/DOCX/PPTX/XLSX 内嵌图表" in diagram_skill
    ppt_master_skill = (
        config_mod.settings.skills_dir / "ppt-master" / "SKILL.md"
    ).read_text(encoding="utf-8")
    assert "普通新建或编辑 `.pptx` 直接使用 `/skills/pptx/SKILL.md`" in ppt_master_skill
    assert (diagram_dir / "references" / "svg_diagrams.md").is_file()
    assert (diagram_dir / "references" / "interactive_simulators.md").is_file()
    assert not (diagram_dir / "references" / "html_diagrams.md").exists()
    media = (config_mod.settings.skills_dir / "media-use" / "SKILL.md").read_text()
    for library in ("HyperFrames", "HTML/CSS/SVG", "GSAP", "Kokoro", "FFmpeg"):
        assert library in media
    assert "禁止使用 Edge TTS" in media
    assert "/skills/hyperframes/SKILL.md" in media and "/skills/kokoro-tts/SKILL.md" in media
    assert "video-finalize.mjs" in media and "hyperframes preview" in media
    todo = load_prompt("middleware/todo")
    assert todo.body == "" and todo.tool_description
    assert "pending" in tutor and "in_progress" in tutor and "completed" in tutor


def test_summary_prompt_supports_framework_format() -> None:
    """摘要模板由 LangChain 官方提供，保留动态消息分隔与后续执行所需信息。"""
    from langchain.agents.middleware.summarization import DEFAULT_SUMMARY_PROMPT

    rendered = DEFAULT_SUMMARY_PROMPT.format(messages="用户：你好\n助手：你好")
    assert "<messages>\nMessages to summarize:\n用户：你好\n助手：你好\n</messages>" in rendered
    assert "## SESSION INTENT" in rendered and "## NEXT STEPS" in rendered


@pytest.mark.asyncio
async def test_tutor_agent_uses_concise_chinese_middleware_prompts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证单主 Agent 使用精炼中文提示词、无 task 工具且保留必需工具与路径槽。"""
    captured: dict[str, Any] = {}

    class _CapturingModel(GenericFakeChatModel):
        """捕获真实发往模型的消息与工具定义列表。"""

        def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
            """记录绑定到模型的工具定义。"""
            captured["tools"] = tools
            return self

        def _stream(
            self, messages: Any, stop: Any = None, run_manager: Any = None, **kwargs: Any
        ) -> Any:
            """记录真实发送的消息列表并委托父类流式输出。"""
            captured["messages"] = messages
            return super()._stream(messages, stop=stop, run_manager=run_manager, **kwargs)

    ws = tmp_path / "ws"
    mem = tmp_path / "mem"
    ws.mkdir()
    mem.mkdir()
    (mem / "AGENTS.md").write_text("# 学习者画像\n- 目标：掌握 Go 并发\n", encoding="utf-8")

    def build_model(runtime: Any, **kwargs: Any) -> _CapturingModel:
        """替换实际客户端创建入口，保持生产构造函数不变。"""
        return _CapturingModel(messages=iter([AIMessage(content="ok")]))

    monkeypatch.setattr("app.agent.roles.tutor.create_model", build_model)
    cfg = config_mod.settings
    agent = TutorAgent(cfg=cfg)
    principal = ChatPrincipal("u1", "c1", ws, mem)
    build_backend(principal, skills_dir=agent.cfg.skills_dir, shell_timeout=2)
    async for _ in stream_tutor(agent,
        [HumanMessage(content="解释一下 goroutine")],
        principal=principal,
        runtime=get_default_model_runtime(),
        reasoning="off",
    ):
        pass

    sys_msgs = [m for m in captured["messages"] if isinstance(m, SystemMessage)]
    assert len(sys_msgs) == 1
    sys_text = str(sys_msgs[0].text)
    assert "# 任务规划与进度" in sys_text
    assert "# 长期学习画像" in sys_text
    assert "# 技能" in sys_text
    assert "当前会话工作目录内完整的任务执行权限" in sys_text
    assert 'files_temp=".temp/"' in sys_text
    assert 'files_memory="/memory/AGENTS.md"' in sys_text
    assert "shell_skills=" not in sys_text
    assert 'shell_workspace=' not in sys_text and 'project=' not in sys_text
    assert 'os="' not in sys_text and 'cpu_cores=' not in sys_text
    for field in ("python", "python_executable", "kokoro_script", "kokoro_models"):
        assert f'{field}="' not in sys_text
    assert "/skills/pptx/SKILL.md" in sys_text
    assert "/skills/kokoro-tts/SKILL.md" in sys_text
    assert "掌握 Go 并发" not in sys_text
    # 确认默认冗长英文样板已被完全替换
    assert "<memory_guidelines>" not in sys_text
    assert "When in doubt, check if a skill exists" not in sys_text
    assert "Important To-Do List Usage Notes" not in sys_text
    assert "{agent_memory}" not in build_system_prompt()
    assert "{skills_list}" in load_prompt("middleware/skills").body
    assert load_prompt("middleware/todo").tool_description

    todo_tools = [t for t in captured["tools"] if getattr(t, "name", None) == "write_todos"]
    assert len(todo_tools) == 1
    assert todo_tools[0].description == load_prompt("middleware/todo").tool_description
    execute = next(t for t in captured["tools"] if t.name == "execute")
    assert execute.description == EXECUTE_TOOL_DESCRIPTION
    assert "# 本地 Shell" in sys_text
    assert "# 视频制作固定技术栈" not in sys_text
    assert build_system_prompt() in sys_text
    assert all(getattr(t, "name", None) != "task" for t in captured["tools"])
    assert "子智能体" not in sys_text and "`task`" not in sys_text
    # 附件工具只保留列出与分页阅读两个，避免提示词再次指向已删除的检索工具。
    attachment_tools = {t.name for t in captured["tools"]} & {
        "list_attachments", "read_document", "find_attachments", "search_document",
    }
    assert attachment_tools == {"list_attachments", "read_document"}
    assert "list_attachments" in sys_text and "read_document" in sys_text
    assert "search_document" not in sys_text and "find_attachments" not in sys_text
