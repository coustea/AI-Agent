"""输入 Token 估算、模型 usage 统计与运行上下文快照持久化测试。"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import tool
from langchain_openai import ChatOpenAI
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.agent import token as token_module
from app.agent.execution.contracts import AgentRunContext, ChatPrincipal, LiveEvent, PersistMessage, RunResult
from app.agent.execution.errors import ContextCapacityError
from app.agent.execution.middleware import RunExecutionMiddleware
from app.agent.token import estimate_input, estimate_text
from app.chat_records import text_blocks
from app.config.config import settings
from app.core.database import session_scope
from app.models import AgentRun, Conversation, User
from app.repositories import conversation as conversation_repo
from app.schemas.chat import SendRunReq, TextContent
from app.services.runs import RunService
from tests.token_support import make_model_spec


@tool
def demo_tool(value: str) -> str:
    """测试工具：原样返回输入值。"""
    return value


def test_estimate_text_uses_tiktoken_or_character_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """空文本为 0；编码器不可用时按 CJK 1 Token/字与其余 4 字符 1 Token 估算。"""
    assert estimate_text("") == 0
    assert estimate_text("hello world") >= 1
    monkeypatch.setattr(token_module, "_encoding", lambda: None)
    assert estimate_text("你好abcd") == 3


def test_estimate_input_returns_total_and_message_type_breakdown() -> None:
    """一次性估算输入总量，并按 system / tools / user / assistant / tool 分类汇总。"""
    messages = [
        HumanMessage(content="请解释 TCP 三次握手"),
        AIMessage(content="好的", tool_calls=[{"id": "c1", "name": "demo_tool", "args": {"value": "x"}}]),
        HumanMessage(content=[{"type": "text", "text": "看这张图"}, {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA"}}]),
    ]
    total, breakdown = estimate_input("你是导师", [demo_tool], messages)
    assert total == sum(item["tokens"] for item in breakdown)
    assert [item["type"] for item in breakdown] == ["system", "tools", "user", "assistant"]
    assert all(item["tokens"] > 0 for item in breakdown)

    tool_total, tool_breakdown = estimate_input(
        "", [], [ToolMessage(content="工具输出", tool_call_id="c1", name="demo_tool")],
    )
    assert tool_breakdown == [{"type": "tool", "tokens": tool_total}]


def _model_request() -> ModelRequest:
    """构造最小模型请求，供中间件 usage 测试使用。"""
    return ModelRequest(
        model=ChatOpenAI(model="unit-test", api_key="k", base_url="http://test.local/v1"),
        messages=[],
        tools=[],
        state={},
    )


@pytest.mark.asyncio
async def test_middleware_emits_usage_context_and_blocks_after_overflow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """响应 usage 计入 usage/context 事件；超过上下文窗口后下一次模型调用被拦截。"""
    events: list[dict[str, Any]] = []
    monkeypatch.setattr("app.agent.execution.middleware.get_stream_writer", lambda: events.append)
    spec = make_model_spec(model="cap-model", context_window=100, max_output_tokens=10)
    run_ctx = AgentRunContext(
        principal=ChatPrincipal("u", "c", tmp_path, tmp_path / "memory"),
        cfg=settings,
        model=spec,
    )
    mw = RunExecutionMiddleware(run_ctx, breakdown=[{"type": "system", "tokens": 40}])
    request = _model_request()

    async def handler(_req: ModelRequest) -> ModelResponse:
        return ModelResponse(result=[AIMessage(
            content="ok",
            usage_metadata={"input_tokens": 80, "output_tokens": 5, "total_tokens": 85},
        )])

    await mw.awrap_model_call(request, handler)
    usage_events = [event for event in events if event.get("type") == "usage"]
    context_events = [event for event in events if event.get("type") == "context"]
    assert usage_events[0]["output_tokens"] == 5
    assert context_events[0]["phase"] == "usage" and context_events[0]["estimated"] is False
    assert context_events[0]["input_tokens"] == 80 and context_events[0]["overflow"] is False
    assert context_events[0]["breakdown"] == [{"type": "system", "tokens": 40}]

    events.clear()

    async def overflow_handler(_req: ModelRequest) -> ModelResponse:
        return ModelResponse(result=[AIMessage(
            content="too long",
            usage_metadata={"input_tokens": 95, "output_tokens": 10, "total_tokens": 105},
        )])

    await mw.awrap_model_call(request, overflow_handler)
    context_events = [event for event in events if event.get("type") == "context"]
    assert context_events[0]["overflow"] is True

    called = False

    async def blocked_handler(_req: ModelRequest) -> ModelResponse:
        nonlocal called
        called = True
        return ModelResponse(result=[AIMessage(content="不应执行")])

    with pytest.raises(ContextCapacityError):
        await mw.awrap_model_call(request, blocked_handler)
    assert called is False


@pytest.mark.asyncio
async def test_run_service_persists_token_totals_and_context_snapshot(
    test_engine: AsyncEngine, temp_roots: tuple[Path, Path],
) -> None:
    """运行结束后落库输入估算、累计输出 Token 与会话上下文快照。"""
    snapshot = {
        "model": "test/model",
        "phase": "estimate",
        "estimated": True,
        "input_tokens": 45,
        "output_tokens": 0,
        "input_budget": 1000,
        "context_window": 1200,
        "overflow": False,
        "breakdown": [{"type": "user", "tokens": 45}],
    }
    usage_snapshot = {**snapshot, "phase": "usage", "estimated": False, "input_tokens": 80, "output_tokens": 12}

    class _Run:
        context_snapshot = snapshot

        async def stream(self):
            """模拟中间件产出的 usage 与 context 事件。"""
            yield LiveEvent("usage", {"input_tokens": 80, "output_tokens": 12, "reasoning_tokens": 3, "cached_tokens": 1})
            yield LiveEvent("context", usage_snapshot)
            yield LiveEvent("usage", {"input_tokens": 90, "output_tokens": 5, "reasoning_tokens": 0, "cached_tokens": 0})
            yield PersistMessage(role="assistant", content_blocks=text_blocks("回答"))
            yield RunResult("completed")

    class _Agent:
        cfg = settings
        enabled = True

        @asynccontextmanager
        async def create_run(self, *args: Any, **kwargs: Any):
            yield _Run()

        async def resolve_model(self, _user_id: str) -> Any:
            from tests.token_support import make_registry

            return make_registry().models[0]

    async with session_scope() as session:
        session.add(User(id="u-token", email="u-token@example.com", username="u-token", password_hash="x"))
        conv = await conversation_repo.create_conversation(session, "u-token")
        conv_id = conv.id

    service = RunService(agent=_Agent())  # type: ignore[arg-type]
    run_resp = await service.start_run(
        user_id="u-token",
        conversation_id=conv_id,
        payload=SendRunReq(
            action="send", content=[TextContent(type="text", text="你好")], reasoning="off",
        ),
    )
    await asyncio.gather(*list(service._tasks.values()), return_exceptions=True)

    async with AsyncSession(test_engine, expire_on_commit=False) as session:
        run_row = (await session.exec(select(AgentRun).where(AgentRun.id == run_resp.id))).one()
        assert (run_row.input_tokens, run_row.output_tokens, run_row.reasoning_tokens, run_row.cached_tokens) == (45, 17, 3, 1)

    async with AsyncSession(test_engine, expire_on_commit=False) as session:
        conversation = (await session.exec(select(Conversation).where(Conversation.id == conv_id))).one()
        assert conversation.context_snapshot["phase"] == "usage"
        context = await service.get_conversation_context(
            session, user_id="u-token", conversation_id=conv_id,
        )
    assert context.model == "test/model"
    assert context.input_tokens == 80 and context.output_tokens == 12
    assert context.breakdown[0].type == "user"
