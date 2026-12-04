"""有效上下文捕获、原生序列化、严格恢复及新表初始化。"""

from __future__ import annotations

from dataclasses import replace
import hashlib
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import (
    AIMessage,
    HumanMessage,
    ToolMessage,
    message_to_dict,
)
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlmodel import SQLModel
from sqlmodel.ext.asyncio.session import AsyncSession

from app.chat import repo
from app.chat.agent import AgentRunContext
from app.chat.agent.tutor import build_tutor_agent
from app.chat.messages import dump_messages, load_messages, project_reasoning, validate_messages
from app.chat.middleware.tokens import count_context_tokens
from app.chat.schemas import RunResult
from app.chat.stream import stream_graph
from app.chat.workspace import ChatPrincipal, build_backend
from app.config import settings
from app.db import init_db
from app.models import Conversation


class BoundModel(FakeMessagesListChatModel):
    """允许生产图绑定工具的离线响应模型。"""

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        """复用既定响应，不连接外部服务。"""
        return self


@pytest.mark.parametrize(
    "broken",
    [
        [{"type": "not-a-message", "data": {}}],
        [{"type": "tool", "data": {"content": "孤立结果", "tool_call_id": "missing"}}],
        [
            {
                "type": "ai",
                "data": {"content": "", "tool_calls": [{"id": "a", "name": "x", "args": {}}]},
            }
        ],
        [{"type": "human", "data": {}}],
        [{"type": "ai", "data": {"content": "", "invalid_tool_calls": [
            {"id": "broken", "name": "write_file", "args": '{"content":', "error": "invalid JSON"},
        ]}}],
    ],
)
def test_corrupt_native_context_is_rejected(broken: list[dict]) -> None:
    """损坏原生消息必须报错，不恢复空历史或伪造普通正文。"""
    with pytest.raises((ValueError, TypeError)):
        load_messages(broken)


def test_native_roundtrip_preserves_tool_protocol_and_strips_reasoning() -> None:
    """保留完整调用、ID 和元数据；思考仅流式展示不持久化。"""
    original = [
        HumanMessage(content="问题", id="user"),
        AIMessage(
            content="正文",
            id="ai",
            additional_kwargs={"reasoning_content": "秘密思考"},
            tool_calls=[{"id": "c", "name": "read_file", "args": {"file_path": "/x"}}],
        ),
        ToolMessage(
            content="结果",
            tool_call_id="c",
            name="read_file",
            status="error",
            artifact={"exit_code": 2},
        ),
    ]
    restored = load_messages(dump_messages(original))
    assert restored[1].id == "ai" and restored[1].tool_calls == original[1].tool_calls
    assert "reasoning_content" not in restored[1].additional_kwargs
    assert restored[2].artifact == {"exit_code": 2} and restored[2].status == "error"
    assert original[1].additional_kwargs["reasoning_content"] == "秘密思考"


@pytest.mark.parametrize("structured", [False, True])
def test_dump_messages_cleans_only_ai_reasoning_in_independent_copy(structured: bool) -> None:
    """序列化清理覆盖全部思考块，不改原对象、非助手消息或工具协议元数据。"""
    content = [
        "正文前缀",
        {"type": "text", "text": "正文内容"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}},
        *[
            {"type": kind, "text": "不持久化的思考"}
            for kind in ("thinking", "reasoning", "reasoning_content", "redacted_thinking")
        ],
    ]
    original = [
        HumanMessage(content="问题", additional_kwargs={"reasoning": "用户数据"}),
        AIMessage(
            content=content if structured else "正文",
            id="native-ai",
            additional_kwargs={
                "reasoning": "思考",
                "reasoning_content": "供应商思考",
                "metadata": {"agent": "tutor"},
            },
            response_metadata={"model": "offline"},
            usage_metadata={"input_tokens": 10, "output_tokens": 2, "total_tokens": 12},
            tool_calls=[{"id": "call", "name": "read_file", "args": {"file_path": "/a.md"}}],
        ),
        ToolMessage(
            content="结果",
            tool_call_id="call",
            status="error",
            artifact={"exit_code": 2},
            additional_kwargs={"reasoning": "工具数据"},
        ),
    ]
    before = [message_to_dict(message) for message in original]
    saved = dump_messages(original)
    expected = [message_to_dict(message) for message in original]
    expected_ai = expected[1]["data"]
    expected_ai["additional_kwargs"] = {"metadata": {"agent": "tutor"}}
    if structured:
        expected_ai["content"] = content[:3]
    assert saved == expected
    assert [message_to_dict(message) for message in original] == before
    validate_messages(load_messages(saved))
    saved[1]["data"]["additional_kwargs"]["metadata"]["agent"] = "changed"
    assert original[1].additional_kwargs["metadata"]["agent"] == "tutor"


async def test_official_summary_snapshot_is_actual_request_not_raw_graph_state(
    tmp_path: Path,
) -> None:
    """多次运行从实际请求快照恢复，不以 Graph messages 或摘要水位推断。"""
    principal = ChatPrincipal("u", "c", tmp_path / "ws", tmp_path / "memory")
    (tmp_path / "skills").mkdir()
    backend = build_backend(principal, skills_dir=tmp_path / 'skills', shell_timeout=2, role='tutor')
    (principal.memory_dir / "AGENTS.md").write_text("学习者")
    # 固定 Prompt 与工具 Schema 约占 1.1 万 Token，预算必须明显高于它才能压缩历史。
    cfg = replace(
        settings,
        skills_dir=tmp_path / "skills",
        agent=replace(
            settings.agent,
            context=replace(settings.agent.context, context_window=32768),
            llm=replace(settings.agent.llm, max_output_tokens=8192),
        ),
    )
    history = [HumanMessage(content="最初约束")]
    for i in range(4):
        history.extend(
            [
                AIMessage(
                    content="",
                    tool_calls=[{"id": f"c{i}", "name": "write_file", "args": {
                        "file_path": str(principal.workspace_dir / f"lesson{i}.md"),
                        "content": "完整写入正文" * 900,
                    }}],
                ),
                ToolMessage(content="写入成功，size_bytes: 16200", tool_call_id=f"c{i}", name="write_file"),
            ]
        )
    history.append(HumanMessage(content="当前问题"))
    for iteration in range(2):
        result = RunResult()
        model = BoundModel(
            responses=[
                *([AIMessage(content="保留最初约束的摘要")] if iteration == 0 else []),
                AIMessage(
                    content="完整最终答案",
                    id=f"final-{iteration}",
                    response_metadata={"native": True},
                )
            ]
        )
        run_ctx = AgentRunContext(principal=principal, result=result, cfg=cfg)
        graph = build_tutor_agent(model, run_ctx)
        async for _ in stream_graph(graph, history, result, principal=principal, cfg=cfg):
            pass
        assert result.context_messages[0].additional_kwargs.get("lc_source") == "summarization"
        assert len(result.context_messages) <= len(history) + 1
        assert result.final_message is not None and result.final_message.id == f"final-{iteration}"
        snapshot = load_messages(dump_messages(result.context_messages))
        validate_messages(snapshot)
        history = [*snapshot, HumanMessage(content="更多上下文" * 200)]
    assert list((principal.workspace_dir / "conversation_history").rglob("*"))
    assert not (principal.workspace_dir / "workspace").exists()


async def test_large_tool_result_is_saved_at_real_workspace_path(tmp_path: Path) -> None:
    """生产图将长工具结果落盘到真实会话目录，并向模型返回相同可读路径。"""
    from langchain_core.tools import tool

    payload = "完整工具输出 password=fake-only\n" + "x" * 90000

    @tool
    def long_output() -> str:
        """返回超过框架归档阈值的虚构工具输出。"""
        return payload

    skills = tmp_path / "skills"
    skills.mkdir()
    principal = ChatPrincipal("u", "c", tmp_path / "workspace/chat/u/c", tmp_path / "memory")
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2, role='tutor')
    model = BoundModel(
        responses=[
            AIMessage(content="", tool_calls=[{"id": "delegate", "name": "task", "args": {
                "subagent_type": "worker", "description": "读取大型工具输出",
            }}]),
            AIMessage(content="", tool_calls=[{"id": "long", "name": "long_output", "args": {}}]),
            AIMessage(content="子任务完成"),
            AIMessage(content="完成"),
        ]
    )
    result = RunResult()
    cfg = replace(settings, skills_dir=skills)
    run_ctx = AgentRunContext(principal=principal, result=result, cfg=cfg)
    graph = build_tutor_agent(model, replace(run_ctx, mcp_tools=tuple([long_output])))
    async for _ in stream_graph(graph, [HumanMessage(content="读取工具结果")], result,
                                principal=principal, cfg=cfg):
        pass
    files = list((principal.workspace_dir / "large_tool_results").rglob("*"))
    saved = next(file for file in files if file.is_file())
    assert saved.read_text() == payload
    assert result.final_message.content == "完成"
    assert backend.download_files(["/" + saved.relative_to(principal.workspace_dir).as_posix()])[0].content.decode() == payload
    assert not (principal.workspace_dir / "workspace").exists()


async def test_init_db_creates_snapshot_tables_and_preserves_existing_rows(
    test_engine: AsyncEngine,
) -> None:
    """开发库从空表初始化后可保存快照，重复启动不会清空已有会话。"""
    async with test_engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.drop_all)
    await init_db()
    async with AsyncSession(test_engine, expire_on_commit=False) as session:
        conv = await repo.create_conversation(session, "u", "新会话")
        assert conv.context_messages == []
        question = await repo.save_user_turn(session, conv, content="问题", input_context=[])
        conv.context_messages = dump_messages([HumanMessage(content="问题")])
        await session.commit()
        conversation_id, question_id = conv.id, question.id
    await init_db()
    async with AsyncSession(test_engine) as session:
        conv = await session.get(Conversation, conversation_id)
        assert load_messages(conv.context_messages)[0].content == "问题"
        question = await repo.get_last_user_message(session, conversation_id)
        assert question.id == question_id and question.input_context == []


def test_pinned_framework_private_hooks_exist() -> None:
    """锁定摘要、上下文编辑与子代理隔离依赖的私有接口；升级框架必须先过此测试。"""
    from deepagents.middleware._state import private_state_field_names
    from deepagents.middleware.summarization import SummarizationMiddleware
    from langchain.agents.middleware import ContextEditingMiddleware

    assert callable(SummarizationMiddleware._apply_event_to_messages)
    assert hasattr(SummarizationMiddleware, "_input_budget")
    assert hasattr(ContextEditingMiddleware, "_resolve_token_counter")
    assert callable(private_state_field_names)


def test_project_reasoning_falls_back_after_summarization() -> None:
    """仅剩摘要触发的 HumanMessage 时仍保留当前轮同源工具思考。"""
    summary = HumanMessage(content="摘要内容", additional_kwargs={"lc_source": "summarization"})
    ai_tool = AIMessage(
        content="",
        tool_calls=[{"id": "c1", "name": "read_file", "args": {"file_path": "a.txt"}}],
        additional_kwargs={"reasoning_content": "先检查文件内容"},
        response_metadata={"model_source": "src-1"},
    )
    projected = project_reasoning([summary, ai_tool], "src-1")
    assert projected[1].additional_kwargs.get("reasoning_content") == "先检查文件内容"


def test_token_counter_ignores_inline_base64_text() -> None:
    """Base64 图片载荷按固定视觉常量估算，不作为普通文本计算巨量 Token。"""
    huge_data_url = "data:image/png;base64," + "A" * 200_000
    msg = HumanMessage(content=[
        {"type": "text", "text": "分析图片"},
        {"type": "image_url", "image_url": {"url": huge_data_url}},
    ])
    tokens = count_context_tokens([msg])
    assert tokens < 2000


async def test_summary_preserves_attachment_index_without_base64_or_vision_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """历史压缩仅裁剪运行时上下文，保留图片真实元数据与分析结论，不传 Base64 也不调视觉模型。"""
    skills = tmp_path / "skills"
    skills.mkdir()
    principal = ChatPrincipal("u", "c", tmp_path / "ws", tmp_path / "memory")
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2, role='tutor')
    img_path = principal.workspace_dir / "attachments" / "math.png"
    img_path.parent.mkdir(parents=True, exist_ok=True)
    img_bytes = b"\x89PNG\r\n\x1a\n" + b"\x01" * 64
    img_path.write_bytes(img_bytes)

    vision_spy = Mock(side_effect=AssertionError("生成摘要禁止调用视觉模型"))
    monkeypatch.setattr("app.chat.tools.vision.get_vision_client", vision_spy)

    captured_prompts: list[str] = []

    class _SummarySpyModel(BoundModel):
        def _generate(self, messages: Any, stop: Any = None, run_manager: Any = None, **kwargs: Any) -> Any:
            captured_prompts.append(str(messages[-1].content))
            return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)

    cfg = replace(
        settings,
        skills_dir=skills,
        agent=replace(
            settings.agent,
            context=replace(settings.agent.context, context_window=32768),
            llm=replace(settings.agent.llm, max_output_tokens=8192),
        ),
    )
    model = _SummarySpyModel(responses=[
        AIMessage(content="## 当前目标\n求解函数极值。\n## 文件附件\n已知分析：待补充。"),
        AIMessage(content="最终回复"),
    ])
    ref = {
        "attachment_id": "img_001",
        "filename": "question.png",
        "stored": "attachments/math.png",
        "mime": "image/png",
        "sha256": hashlib.sha256(img_bytes).hexdigest(),
    }
    history = [
        HumanMessage(
            content=[
                {"type": "text", "text": "分析这道数学题"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "A" * 4000}},
            ],
            additional_kwargs={"attachment_refs": [ref]},
        ),
        AIMessage(content="", tool_calls=[{"id": "v1", "name": "review", "args": {"image_url": "attachments/math.png", "prompt": "识别题目"}}]),
        ToolMessage(content="这是一道函数求导与极值计算题。", name="review", tool_call_id="v1"),
        AIMessage(content="步骤一完成" + "填充内容" * 3000),
        HumanMessage(content="重新讲解第一张图中的题目"),
    ]
    result = RunResult()
    run_ctx = AgentRunContext(principal=principal, result=result, cfg=cfg)
    graph = build_tutor_agent(model, run_ctx)
    async for _ in stream_graph(graph, history, result, principal=principal, cfg=cfg):
        pass

    assert len(captured_prompts) == 2
    assert "A" * 100 not in captured_prompts[0]
    assert "attachments/math.png" in captured_prompts[0]
    assert "这是一道函数求导与极值计算题。" in captured_prompts[0]
    summary_text = str(result.context_messages[0].content)
    assert "img_001" in summary_text
    assert "question.png" in summary_text
    assert "attachments/math.png" in summary_text
    assert img_path.read_bytes() == img_bytes
    vision_spy.assert_not_called()
