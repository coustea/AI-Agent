"""统一 Prompt 加载与静/动态 XML 构建器单元测试。"""

from __future__ import annotations

import os
import platform
from pathlib import Path
from typing import Any

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

import app.config as config_mod
from app.chat.agent.tutor import TutorAgent
from app.chat.context import PreparedTurn
from app.chat.middleware.filesystem import WORKSPACE_EXECUTE_DESCRIPTION
from app.chat.prompt import (
    AttachmentBlockInput,
    build_doc_planner_messages,
    build_user_message,
    build_vision_prompt,
    build_xml_block,
    join_blocks,
    load_prompt,
)
from app.chat.schemas import RunResult
from app.chat.workspace import ChatPrincipal, build_backend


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


def test_static_prompt_loading_and_tutor_environment() -> None:
    """校验角色元数据、精简指令与明确报错，不接受旧路径或旧 XML 模板。"""
    for name in ("agents/tutor", "agents/explorer", "agents/worker", "workspace",
                 "middleware/summary", "middleware/todo", "middleware/skills",
                 "middleware/memory", "tasks/doc_planner", "tasks/vision"):
        prompt = load_prompt(name)
        assert prompt.name == Path(name).name and prompt.description and prompt.body
        assert "<identity>" not in prompt.body
    with pytest.raises(FileNotFoundError):
        load_prompt("tutor")
    tutor = load_prompt("agents/tutor").body
    assert "同一次模型响应" in tutor and "逐文件制作前用 task 委派" in tutor
    assert "禁止调用任何工具" not in tutor and "<action_policy>" not in tutor
    assert "直接调用 MCP、检索、文件和命令工具" in tutor
    assert "禁止把用户的完整需求或全部功能整体交给 Worker" in tutor
    worker = load_prompt("agents/worker")
    assert "只负责一个边界明确的局部模块" in worker.description
    assert "不接管整体任务" in worker.body
    workspace = load_prompt("workspace").body
    assert "小文件一次完成" in workspace and "1000" not in workspace
    assert "--no-sync --project" in workspace and "不提供宿主机沙箱隔离" in workspace
    assert "1000" not in load_prompt("middleware/skills").body
    for text in (tutor, workspace, load_prompt("agents/worker").body):
        assert "Kokoro" not in text and "HyperFrames" not in text


def test_summary_prompt_supports_deepagents_format() -> None:
    """摘要模板保留动态消息分隔及后续执行所需信息。"""
    prompt = load_prompt("middleware/summary", variables=("messages",))
    rendered = prompt.body.format(messages="用户：你好\n助手：你好")
    assert "<messages>\n用户：你好\n助手：你好\n</messages>" in rendered
    assert "真实写入进度" in rendered and "子任务" in rendered


@pytest.mark.parametrize("text,variables", [
    ("# 没有元数据", ()),
    ("---\nname: sample\ndescription: []\n---\n正文", ()),
    ("---\nname: wrong\ndescription: 描述\n---\n正文", ()),
    ("---\nname: sample\ndescription: 描述\n---\n{unknown}", ("messages",)),
    ("---\nname: sample\ndescription: 描述\n---\n{messages}", ("messages", "extra")),
])
def test_prompt_rejects_invalid_metadata_and_template_variables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str, variables: tuple[str, ...],
) -> None:
    """错误模板在装配时明确失败，不返回空提示词或使用旧格式。"""
    from app.chat import prompt as module

    (tmp_path / "sample.md").write_text(text)
    monkeypatch.setattr(module, "_PROMPTS_DIR", tmp_path)
    load_prompt.cache_clear()
    try:
        with pytest.raises(ValueError):
            load_prompt("sample", variables=variables)
    finally:
        load_prompt.cache_clear()


def test_dynamic_turn_history_planner_and_vision_prompts() -> None:
    """验证单轮用户消息、历史附件块、文档规划器消息与图片视觉提示词均按统一 XML 规范构建。"""
    msg = build_user_message(
        today="2026-11-27",
        question="请帮我检查第 2 行报错",
        attachments=[
            AttachmentBlockInput(
                filename='err "1".png',
                kind="image",
                path="/tmp/test-session/attachments/img1.png",
                status="available",
                body="### 图片完整信息\nNullPointerException",
            )
        ],
    )
    assert isinstance(msg, HumanMessage)
    text = str(msg.content)
    assert "<turn_context>" in text and "今天是 2026-11-27。" in text
    assert "工作区已有内容" not in text
    assert 'name="err &quot;1&quot;.png"' in text
    assert "NullPointerException" in text

    planner_msgs = build_doc_planner_messages(
        filename="os.pdf",
        question="死锁怎么避免？",
        doc_map="[C1] 银行家算法 — 安全性检查",
    )
    assert len(planner_msgs) == 2
    assert isinstance(planner_msgs[0], SystemMessage) and "文档检索规划" in str(
        planner_msgs[0].content
    )
    assert isinstance(planner_msgs[1], HumanMessage)
    assert "<document_map>" in str(planner_msgs[1].content)
    assert "<user_question>\n死锁怎么避免？\n</user_question>" in str(planner_msgs[1].content)

    vision_prompt = build_vision_prompt(filename="code.png", question="  ")
    assert '<image_context filename="code.png">' in vision_prompt
    assert "请解析图片内容" in vision_prompt
    assert "无法辨识" in vision_prompt

    empty_ws_msg = build_user_message(today="2026-11-27", question="什么是闭包？")
    assert "工作区目前为空" not in str(empty_ws_msg.content)
    assert "什么是闭包？" in str(empty_ws_msg.content)


@pytest.mark.asyncio
async def test_tutor_agent_uses_concise_chinese_middleware_prompts(tmp_path: Path) -> None:
    """验证 TutorAgent 原地替换 TodoList/Memory/Skills 英文样板为精炼中文提示词且保留必需槽。"""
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

    agent = TutorAgent(model=_CapturingModel(messages=iter([AIMessage(content="ok")])))
    prepared = PreparedTurn(
        principal=ChatPrincipal(
            user_id="u1", conversation_id="c1", workspace_dir=ws, memory_dir=mem
        ),
        messages=[HumanMessage(content="解释一下 goroutine")],
    )
    backend = build_backend(prepared.principal, skills_dir=agent.cfg.skills_dir, shell_timeout=2)
    async for _ in agent.stream_run(prepared, RunResult(), backend):
        pass

    sys_msgs = [m for m in captured["messages"] if isinstance(m, SystemMessage)]
    assert len(sys_msgs) == 1
    sys_text = str(sys_msgs[0].content)
    assert "# 协调子任务" in sys_text
    assert "# 任务进度" in sys_text
    assert "# 长期记忆" in sys_text
    assert "# 技能" in sys_text
    assert f'workspace="{ws}"' in sys_text
    assert f'memory="{mem / "AGENTS.md"}"' in sys_text
    assert f'skills="{agent.cfg.skills_dir}"' in sys_text
    assert f'os="{platform.system()}"' in sys_text
    assert f'arch="{platform.machine()}"' in sys_text
    assert f'cpu_cores="{os.cpu_count() or 0}"' in sys_text
    for field in ("python", "python_executable", "kokoro_script", "kokoro_models"):
        assert f'{field}="' not in sys_text
    assert str(agent.cfg.skills_dir / "pptx/SKILL.md") in sys_text
    assert str(agent.cfg.skills_dir / "kokoro-tts/SKILL.md") in sys_text
    assert "掌握 Go 并发" in sys_text
    # 确认默认冗长英文样板已被完全替换
    assert "<memory_guidelines>" not in sys_text
    assert "When in doubt, check if a skill exists" not in sys_text
    assert "Important To-Do List Usage Notes" not in sys_text
    assert "{agent_memory}" in load_prompt("middleware/memory").body
    assert "{skills_list}" in load_prompt("middleware/skills").body
    assert load_prompt("middleware/todo").tool_description

    todo_tools = [t for t in captured["tools"] if getattr(t, "name", None) == "write_todos"]
    assert len(todo_tools) == 1
    assert todo_tools[0].description == load_prompt("middleware/todo").tool_description
    execute = next(t for t in captured["tools"] if t.name == "execute")
    assert execute.description == WORKSPACE_EXECUTE_DESCRIPTION
    assert "# 复用运行环境" in sys_text


def test_config_requires_explicit_context_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """验证主文本模型启用时必须显式配置正整数 agent.llm.context_window，禁止隐式硬编码 128000。"""
    base_raw: dict[str, Any] = {
        "agent": {
            "llm": {
                "max_tokens": 8192,
                "base_url": "https://example.com/v2",
                "api_key": "sk-test",
                "model": "test-model",
            }
        }
    }
    monkeypatch.setattr(config_mod, "_RAW", base_raw)
    with pytest.raises(ValueError, match="context_window"):
        config_mod.load_settings()

    monkeypatch.setattr(
        config_mod,
        "_RAW",
        {"agent": {"llm": {**base_raw["agent"]["llm"], "context_window": 0}}},
    )
    with pytest.raises(ValueError, match="context_window"):
        config_mod.load_settings()

    monkeypatch.setattr(
        config_mod,
        "_RAW",
        {"agent": {"llm": {**base_raw["agent"]["llm"], "context_window": 1048576}}},
    )
    loaded = config_mod.load_settings()
    assert loaded.agent.llm.context_window == 1048576

    monkeypatch.setattr(config_mod, "_RAW", {"agent": {"llm": {}}})
    disabled = config_mod.load_settings()
    assert disabled.agent.llm.context_window == 0


def test_config_loads_shell_environment_names(monkeypatch: pytest.MonkeyPatch) -> None:
    """环境透传配置默认关闭，显式列表仅保存变量名称。"""
    monkeypatch.setattr(config_mod, "_RAW", {})
    assert config_mod.load_settings().agent.execution.shell_env_passthrough == []
    names = ["TOOLCHAIN_ROOT", "SDK_PATH"]
    monkeypatch.setattr(config_mod, "_RAW", {"agent": {"execution": {"shell_env_passthrough": names}}})
    assert config_mod.load_settings().agent.execution.shell_env_passthrough == names


@pytest.mark.parametrize("names", [None, "PATH", {"PATH": "/bin"}, [1], [""], ["A=B"], ["bad name"]])
def test_config_rejects_invalid_environment_names(
    monkeypatch: pytest.MonkeyPatch, names: Any,
) -> None:
    """错误的环境名称配置在启动时直接报错，不退化成整包继承环境。"""
    monkeypatch.setattr(config_mod, "_RAW", {"agent": {"execution": {"shell_env_passthrough": names}}})
    with pytest.raises(ValueError, match="shell_env_passthrough"):
        config_mod.load_settings()


@pytest.mark.parametrize("override,match", [
    ({"max_tokens": 16, "max_completion_tokens": 16}, "只能填写一个"),
    ({"extra_body": {"tools": []}}, "额外参数"),
    ({"thinking_extra_body": {"max_tokens": 1}}, "额外参数"),
    ({"protocol": {}}, "protocol"),
])
def test_agent_llm_rejects_conflicting_request_fields(
    monkeypatch: pytest.MonkeyPatch, override: dict[str, Any], match: str,
) -> None:
    """在构造客户端前拒绝冲突预算、旧协议段和覆盖受保护字段的参数。"""
    monkeypatch.setattr(config_mod, "_RAW", {"agent": {"llm": override}})
    with pytest.raises(ValueError, match=match):
        config_mod.load_settings()
