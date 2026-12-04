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
from deepagents.middleware.filesystem import EXECUTE_TOOL_DESCRIPTION
from app.chat.prompt import (
    AttachmentBlockInput,
    build_doc_planner_messages,
    build_user_message,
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
                 "middleware/memory", "tasks/doc_planner"):
        prompt = load_prompt(name)
        assert prompt.name == Path(name).name and prompt.description and prompt.body
        assert "<identity>" not in prompt.body
    with pytest.raises(FileNotFoundError):
        load_prompt("tutor")
    tutor = load_prompt("agents/tutor").body
    assert "同一次模型响应" in tutor and "并发委派无依赖模块" in tutor
    assert "禁止调用任何工具" not in tutor and "<action_policy>" not in tutor
    assert "未直接提供的 MCP 操作交给 worker" in tutor
    assert "禁止把用户的完整需求或全部功能整体交给 Worker" in tutor
    worker = load_prompt("agents/worker")
    assert "只负责一个边界明确的局部模块" in worker.description
    assert "不接管整体任务" in worker.body
    workspace = load_prompt("workspace").body
    assert "`write_file` 写入完整内容" in workspace and "1000" not in workspace
    assert ".venv/bin/python" in workspace and "不提供操作系统级沙箱隔离" in workspace
    assert "继承宿主机系统环境变量" in workspace and "不在代码中注入" in workspace and "变量不会跨调用保留" in workspace
    assert "端到端直接渲染并交付完整的 `.mp4` 成品" in workspace
    assert "不得启动 `hyperframes preview`" in workspace
    assert "禁止直接写入 `output/`" in workspace
    assert "/.temp/" in workspace and "仅放顶层最终成品文件" in workspace
    assert "1000" not in load_prompt("middleware/skills").body
    assert "必须先调用 `write_todos`" in tutor and "再通过 `task`" in tutor
    assert "不为满足形式重复调用" in tutor
    assert "不把整部视频交给一个 Worker" in tutor
    for library in ("HyperFrames", "HTML/CSS/SVG", "GSAP", "Kokoro", "Stable Audio 3", "FFmpeg"):
        assert library in workspace
    assert "禁止使用 Edge TTS" in workspace
    assert "必须亲自读取" in workspace and "不能仅依赖 Explorer 的摘要" in workspace
    assert "video-finalize.mjs" in workspace
    todo = load_prompt("middleware/todo").body
    assert "旧 Todo 或历史方案与当前固定技术栈冲突" in todo
    assert "不重复创建或委派已完成工作" in todo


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


def test_dynamic_turn_history_and_planner_prompts() -> None:
    """用户消息保留图片引用，文档规划器消息按统一 XML 规范构建。"""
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
                stored="attachments/img1.png",
                mime="image/png",
                sha256="a" * 64,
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
    backend = build_backend(prepared.principal, skills_dir=agent.cfg.skills_dir, shell_timeout=2, role='tutor')
    async for _ in agent.stream_run(prepared, RunResult()):
        pass

    sys_msgs = [m for m in captured["messages"] if isinstance(m, SystemMessage)]
    assert len(sys_msgs) == 1
    sys_text = str(sys_msgs[0].content)
    assert "# 协调子任务" in sys_text
    assert "# 任务进度" in sys_text
    assert "# 长期记忆" in sys_text
    assert "# 技能" in sys_text
    assert f'shell_workspace="{ws}"' in sys_text
    assert 'files_temp="/.temp/"' in sys_text
    assert f'shell_temp="{(ws / ".temp").resolve()}"' in sys_text
    assert 'files_memory="/memory/AGENTS.md"' in sys_text
    assert f'shell_skills="{agent.cfg.skills_dir}"' in sys_text
    assert f'os="{platform.system()}"' in sys_text
    assert f'arch="{platform.machine()}"' in sys_text
    assert f'cpu_cores="{os.cpu_count() or 0}"' in sys_text
    for field in ("python", "python_executable", "kokoro_script", "kokoro_models"):
        assert f'{field}="' not in sys_text
    assert "/skills/pptx/SKILL.md" in sys_text
    assert "/skills/kokoro-tts/SKILL.md" in sys_text
    assert "掌握 Go 并发" not in sys_text
    # 确认默认冗长英文样板已被完全替换
    assert "<memory_guidelines>" not in sys_text
    assert "When in doubt, check if a skill exists" not in sys_text
    assert "Important To-Do List Usage Notes" not in sys_text
    assert "{agent_memory}" not in load_prompt("middleware/memory").body
    assert "{skills_list}" in load_prompt("middleware/skills").body
    assert load_prompt("middleware/todo").tool_description

    todo_tools = [t for t in captured["tools"] if getattr(t, "name", None) == "write_todos"]
    assert len(todo_tools) == 1
    assert todo_tools[0].description == load_prompt("middleware/todo").tool_description
    execute = next(t for t in captured["tools"] if t.name == "execute")
    assert execute.description == EXECUTE_TOOL_DESCRIPTION
    assert "# 运行环境与命令规范" in sys_text
    assert "# 视频制作固定技术栈" in sys_text
    assert "禁止使用 Edge TTS" in sys_text
    assert "必须先调用 `write_todos`" in sys_text
    assert any(t.name == "task" for t in captured["tools"])


def test_config_requires_explicit_context_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """Harness 的窗口可独立配置，零窗口和超过窗口的输出预算须在启动时拒绝。"""
    for window in (0, 4096):
        monkeypatch.setattr(config_mod, "_RAW", {"agent": {"context": {"context_window": window}}})
        with pytest.raises(ValueError, match="context_window"):
            config_mod.load_settings()
    monkeypatch.setattr(config_mod, "_RAW", {"agent": {"context": {"context_window": 1048576}}})
    assert config_mod.load_settings().agent.context.context_window == 1048576


@pytest.mark.parametrize("override,match", [
    ({"max_tokens": 16, "max_completion_tokens": 16}, "max_tokens"),
    ({"extra_body": {"tools": []}}, "extra_body"),
    ({"thinking_extra_body": {"max_tokens": 1}}, "extra_body"),
    ({"protocol": {}}, "protocol"),
])
def test_agent_llm_rejects_conflicting_request_fields(
    monkeypatch: pytest.MonkeyPatch, override: dict[str, Any], match: str,
) -> None:
    """在构造客户端前拒绝冲突预算、旧协议段和覆盖受保护字段的参数。"""
    monkeypatch.setattr(config_mod, "_RAW", {"agent": {"llm": override}})
    with pytest.raises(ValueError, match=match):
        config_mod.load_settings()
