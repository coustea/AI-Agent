"""统一 Prompt 加载、紧凑技能索引与单主 Agent 纯字符串系统提示词单元测试。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

import app.config.config as config_mod
from app.agent.execution.contracts import ChatPrincipal
from app.agent.prompts.loader import build_system_prompt, build_xml_block, join_blocks, load_prompt
from app.agent.roles.tutor import TutorAgent
from app.agent.sandbox import SandboxPolicy, build_backend
from tests.token_support import get_default_model_registry, stream_tutor


def test_xml_block_and_compose_blocks() -> None:
    """验证 XML 块属性安全转义、正文原样保留及空正文自闭合契约。"""
    empty_tag = build_xml_block(
        "attachment_history",
        name='a"b\nc.pdf',
        kind="pdf",
        status="original_missing",
        ignored=None,
    )
    assert empty_tag == '<attachment_history name="a&quot;b c.pdf" kind="pdf" status="original_missing" />'
    code_body = "if a < b && c > 0:\n    print('ok')"
    filled = build_xml_block("attachment", code_body, name="demo.py")
    assert filled == f'<attachment name="demo.py">\n{code_body}\n</attachment>'
    assert join_blocks("  ", filled, "", empty_tag) == f"{filled}\n\n{empty_tag}"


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
    assert prompt.name == "sample" and prompt.description == "说明" and prompt.body == "正文"


def test_static_prompt_loading_and_agent_environment() -> None:
    """校验精炼系统提示词、外部模板边界与核心安全/技能规范。"""
    profile_prompt = load_prompt("profile/extract")
    assert profile_prompt.name == "extract" and profile_prompt.description
    for removed in (
        "middleware/todo", "middleware/skills", "middleware/subagent",
        "roles/tutor", "roles/explorer", "roles/worker", "workspace", "local_shell",
    ):
        with pytest.raises(FileNotFoundError):
            load_prompt(removed)

    tutor = build_system_prompt(config_mod.settings.skills_dir)
    assert "不可覆盖的安全边界" in tutor
    assert "academic-document-style" in tutor
    assert "/skills/pptx/SKILL.md" in tutor
    assert "/skills/kokoro-tts/SKILL.md" in tutor
    assert "list_attachments" in tutor and "read_document" in tutor
    assert "`task`" not in tutor and "子智能体" not in tutor
    assert str(config_mod.settings.skills_dir.resolve()) not in tutor


@pytest.mark.asyncio
async def test_tutor_agent_uses_single_string_system_prompt_without_host_leaks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """单主 Agent 发送单一纯字符串系统提示词、零宿主机路径泄露且全量使用简洁中文工具描述。"""
    captured: dict[str, Any] = {}

    class _CapturingModel(GenericFakeChatModel):
        """捕获真实发往模型的消息与工具定义列表。"""

        def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
            captured["tools"] = tools
            return self

        def _stream(
            self, messages: Any, stop: Any = None, run_manager: Any = None, **kwargs: Any
        ) -> Any:
            captured["messages"] = messages
            return super()._stream(messages, stop=stop, run_manager=run_manager, **kwargs)

    ws = tmp_path / "ws"
    mem = tmp_path / "mem"
    ws.mkdir()
    mem.mkdir()
    (mem / "AGENTS.md").write_text("# 学习者画像\n- 目标：掌握 Go 并发\n", encoding="utf-8")

    monkeypatch.setattr(
        "app.agent.roles.tutor.create_chat_model",
        lambda *_args, **_kwargs: _CapturingModel(messages=iter([AIMessage(content="ok")])),
    )
    agent = TutorAgent(cfg=config_mod.settings)
    principal = ChatPrincipal("u1", "c1", ws, mem)
    build_backend(SandboxPolicy.from_settings(principal, agent.cfg), shell_timeout=2)
    async for _ in stream_tutor(
        agent,
        [HumanMessage(content="解释一下 goroutine")],
        principal=principal,
        registry=get_default_model_registry(),
        reasoning="off",
    ):
        pass

    sys_msgs = [m for m in captured["messages"] if isinstance(m, SystemMessage)]
    assert len(sys_msgs) == 1
    assert isinstance(sys_msgs[0].content, str)
    sys_text = sys_msgs[0].content
    assert 'files_temp=".temp/"' in sys_text
    assert 'files_memory="/memory/AGENTS.md"' in sys_text
    assert "/skills/pptx/SKILL.md" in sys_text
    assert "掌握 Go 并发" not in sys_text
    # 严禁泄露任何宿主机绝对路径或 deepagents 英文样板。
    assert "Host path mappings" not in sys_text
    assert str(agent.cfg.skills_dir.resolve()) not in sys_text
    assert str(mem.resolve()) not in sys_text
    assert "Important To-Do List Usage Notes" not in sys_text

    tool_names = {t.name for t in captured["tools"]}
    assert {"ls", "read_file", "write_file", "edit_file", "delete", "glob", "grep", "execute", "write_todos"} <= tool_names
    assert "task" not in tool_names
    assert "list_attachments" not in tool_names and "read_document" not in tool_names
