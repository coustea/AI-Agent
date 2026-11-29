"""统一 Prompt 加载与静/动态 XML 构建器单元测试。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

import app.config as config_mod
from app.chat.agent import TutorAgent
from app.chat.context import PreparedTurn
from app.chat.middleware.filesystem import WORKSPACE_EXECUTE_DESCRIPTION
from app.chat.prompt import (
    TODO_TOOL_DESCRIPTION,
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
    """验证 6 份静态模板均可加载、缺失报错，以及主助教提示词环境块拼装。"""
    for name in ("tutor", "explorer", "worker", "summary", "doc_planner", "vision"):
        assert load_prompt(name)

    with pytest.raises(FileNotFoundError):
        load_prompt("non_existent_prompt_template")

    assert "<identity>" in load_prompt("explorer") and "<rules>" in load_prompt("explorer")
    assert "<identity>" in load_prompt("worker") and "<rules>" in load_prompt("worker")

    prompt = load_prompt("tutor")
    assert "<identity>" in prompt
    assert "<action_policy>" in prompt
    assert "直接文字回答（禁止调用任何工具）" in prompt
    assert "Incremental File Writing" in prompt
    assert 'append_file(file_path, content, offset)' in load_prompt("writing")
    assert "$WORKSPACE" in prompt
    assert "不提供宿主机沙箱隔离" in prompt
    assert "Incremental File Writing" in load_prompt("worker")
    for text in (prompt, load_prompt("worker"), WORKSPACE_EXECUTE_DESCRIPTION):
        assert "不得自动安装依赖" not in text and "不自动安装依赖" not in text
        assert "自行下载、安装、配置并验证" in text
        assert "非特权的用户级或现有包管理器安装" in text
        assert "作为工作区写入约定的例外" in text
        assert "仅在确认必须使用 sudo、root、管理员权限或输入密码时" in text
        assert "未执行成功的检查不得标为完成" in text
    assert "严格只读，不修改任何文件" in load_prompt("explorer")


def test_summary_prompt_supports_deepagents_format() -> None:
    """验证滚动摘要模板可直接被 SummarizationMiddleware 的 .format(messages=...) 安全渲染。"""
    rendered = load_prompt("summary").format(messages="用户：你好\n助手：你好")
    assert "<messages>\n用户：你好\n助手：你好\n</messages>" in rendered
    for section in (
        "## 当前目标",
        "## 用户约束",
        "## 已确认事实",
        "## 执行进度",
        "## 文件附件",
        "## 下一步",
    ):
        assert section in rendered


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
    assert isinstance(planner_msgs[0], SystemMessage) and "<output_contract>" in str(
        planner_msgs[0].content
    )
    assert isinstance(planner_msgs[1], HumanMessage)
    assert "<document_map>" in str(planner_msgs[1].content)
    assert "<user_question>\n死锁怎么避免？\n</user_question>" in str(planner_msgs[1].content)

    vision_prompt = build_vision_prompt(filename="code.png", question="  ")
    assert '<image_context filename="code.png">' in vision_prompt
    assert "请解析图片内容" in vision_prompt
    assert "### 图片完整信息" in vision_prompt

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
    assert "<action_policy>" in sys_text
    assert "<todo_policy>" in sys_text
    assert "<memory_policy>" in sys_text
    assert "<skills_policy>" in sys_text
    assert f'workspace="{ws}"' in sys_text
    assert f'memory="{mem / "AGENTS.md"}"' in sys_text
    assert f'skills="{agent.cfg.skills_dir}"' in sys_text
    assert str(agent.cfg.skills_dir / "pptx/SKILL.md") in sys_text
    assert "掌握 Go 并发" in sys_text
    # 确认默认冗长英文样板已被完全替换
    assert "<memory_guidelines>" not in sys_text
    assert "When in doubt, check if a skill exists" not in sys_text
    assert "Important To-Do List Usage Notes" not in sys_text
    assert "{agent_memory}" in load_prompt("memory")
    assert "{skills_list}" in load_prompt("skills")
    assert "write_todos" in load_prompt("todo")

    todo_tools = [t for t in captured["tools"] if getattr(t, "name", None) == "write_todos"]
    assert len(todo_tools) == 1
    assert todo_tools[0].description == TODO_TOOL_DESCRIPTION
    execute = next(t for t in captured["tools"] if t.name == "execute")
    assert execute.description == WORKSPACE_EXECUTE_DESCRIPTION
    assert "按需配置运行环境" in sys_text


def test_config_requires_explicit_context_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """验证主文本模型启用时必须显式配置正整数 models.text.context_window，禁止隐式硬编码 128000。"""
    base_raw: dict[str, Any] = {
        "models": {
            "text": {
                "provider": "spark",
                "base_url": "https://example.com/v2",
                "api_key": "sk-test",
                "model_name": "spark-x2.6",
            }
        }
    }
    monkeypatch.setattr(config_mod, "_RAW", base_raw)
    with pytest.raises(ValueError, match="context_window"):
        config_mod.load_settings()

    monkeypatch.setattr(
        config_mod,
        "_RAW",
        {"models": {"text": {**base_raw["models"]["text"], "context_window": 0}}},
    )
    with pytest.raises(ValueError, match="context_window"):
        config_mod.load_settings()

    monkeypatch.setattr(
        config_mod,
        "_RAW",
        {"models": {"text": {**base_raw["models"]["text"], "context_window": 1048576}}},
    )
    loaded = config_mod.load_settings()
    assert loaded.text_model.context_window == 1048576

    monkeypatch.setattr(config_mod, "_RAW", {"models": {"text": {}}})
    disabled = config_mod.load_settings()
    assert disabled.text_model.context_window == 0
