"""运行错误分类与历史消息 run_error 透传测试。"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import patch

import httpx
import openai
import pytest
from langchain.agents.middleware.model_call_limit import ModelCallLimitExceededError
from langchain_core.exceptions import ContextOverflowError

from app.agent.execution.errors import classify_run_error
from app.agent.llm import ModelError
from app.config.config import settings
from app.models import AgentRun, Message
from app.services import messages as messages_service
from app.services.runs import RunService


def _forbidden_absent(message: str) -> None:
    """断言对外提示不包含底层异常类名、内部地址或日志标记。"""
    for token in ("http://", "OpenAI", "RateLimitError", "provider_request_id", "chunks_received", "底层原因"):
        assert token not in message


def test_classify_run_error_maps_operational_and_internal_errors() -> None:
    """各类异常均转换为清晰中文提示与稳定错误码，并区分预期外部故障与内部异常。"""
    request = httpx.Request("POST", "http://test.local/v1/chat/completions")
    rate_err = openai.RateLimitError(
        "Too many requests.",
        response=httpx.Response(429, request=request, headers={"x-request-id": "req-429"}),
        body=None,
    )
    cat, msg, operational = classify_run_error(rate_err)
    assert cat == "rate_limit" and operational is True
    assert "限流" in msg
    _forbidden_absent(msg)

    perm_err = openai.PermissionDeniedError(
        "forbidden",
        response=httpx.Response(403, request=request),
        body=None,
    )
    cat, msg, operational = classify_run_error(perm_err)
    assert cat == "auth_error" and operational is True
    assert "鉴权失败" in msg
    _forbidden_absent(msg)

    cat, msg, operational = classify_run_error(ContextOverflowError("context exceeded"))
    assert cat == "context_overflow" and operational is True
    assert "上下文" in msg
    _forbidden_absent(msg)

    from app.agent.execution.errors import ContextCapacityError

    cat, msg, operational = classify_run_error(ContextCapacityError("上下文已超出容量，请新建对话"))
    assert cat == "context_overflow" and operational is True
    assert "新建对话" in msg
    _forbidden_absent(msg)

    cat, msg, operational = classify_run_error(asyncio.TimeoutError())
    assert cat == "timeout" and operational is True
    assert "超时" in msg
    _forbidden_absent(msg)

    # 上游整体请求超时返回标准 504 OpenAI 错误体（code=timeout），后端按标准错误码归类为超时。
    timeout_body = {"message": "upstream request timeout", "type": "timeout", "code": "timeout"}
    upstream_timeout = openai.InternalServerError(
        "upstream request timeout",
        response=httpx.Response(504, request=request),
        body=timeout_body,
    )
    cat, msg, operational = classify_run_error(upstream_timeout)
    assert cat == "timeout" and operational is True
    assert "超时" in msg
    _forbidden_absent(msg)

    cat, msg, operational = classify_run_error(
        ModelCallLimitExceededError(thread_limit=200, run_limit=200, thread_count=0, run_count=200)
    )
    assert cat == "call_limit" and operational is True
    assert "200" in msg
    _forbidden_absent(msg)

    cat, msg, operational = classify_run_error(ModelError("模型 foo 已不在可用目录中，请重新选择模型"))
    assert cat == "model_error" and operational is True
    assert "foo" in msg
    _forbidden_absent(msg)

    cat, msg, operational = classify_run_error(RuntimeError("secret database crash"))
    assert cat == "internal_error" and operational is False
    assert "secret database crash" not in msg


async def test_failed_run_keeps_message_body_clean_and_exposes_run_error(
    test_engine: object, tmp_path: Path,
) -> None:
    """运行失败时不把错误文案写入助手正文，而是保存在 AgentRun.error 并由 list_messages 透出 run_error。"""
    from sqlalchemy.ext.asyncio import AsyncEngine
    from sqlmodel import select
    from sqlmodel.ext.asyncio.session import AsyncSession

    from app.models import Conversation, User
    from app.schemas.chat import SendRunReq, TextContent

    engine: AsyncEngine = test_engine  # type: ignore[assignment]
    async with AsyncSession(engine, expire_on_commit=False) as session:
        user = User(id="u-err", username="err", email="err@example.com", password_hash="x")
        conv = Conversation(id="c-err", user_id=user.id, title="测试报错")
        session.add(user)
        session.add(conv)
        await session.commit()

    class FailingAgent:
        """模拟 Agent 执行层分类后的 429 限流终态。"""

        cfg = settings
        enabled = True

        @asynccontextmanager
        async def create_run(self, *args: object, **kwargs: object):
            """创建仅产出分类失败终态的本轮 Agent。"""
            from app.agent.execution.contracts import RunResult

            class _Run:
                """失败运行句柄。"""

                context_snapshot = {
                    "model": "test/model", "phase": "estimate", "estimated": True,
                    "input_tokens": 10, "output_tokens": 0, "input_budget": 1000,
                    "context_window": 1200, "overflow": False, "breakdown": [],
                }

                async def stream(self):
                    """产出限流失败终态。"""
                    yield RunResult("failed", "模型当前请求过多，正在限流，请稍等片刻后继续或切换其他模型", "rate_limit")

            yield _Run()

    service = RunService(agent=FailingAgent())  # type: ignore[arg-type]
    run_resp = await service.start_run(
        user_id="u-err",
        conversation_id="c-err",
        payload=SendRunReq(
            action="send", content=[TextContent(type="text", text="你好")], reasoning="off",
        ),
    )
    await asyncio.gather(*list(service._tasks.values()), return_exceptions=True)

    async with AsyncSession(engine, expire_on_commit=False) as session:
        run_row = (await session.exec(select(AgentRun).where(AgentRun.id == run_resp.id))).one()
        assert run_row.status == "failed"
        assert run_row.error_code == "rate_limit"
        assert "限流" in run_row.error
        _forbidden_absent(run_row.error)

        msg_rows = list((await session.exec(
            select(Message).where(Message.conversation_id == "c-err", Message.role == "assistant")
        )).all())
        assert len(msg_rows) == 1
        assert msg_rows[0].content_blocks == []

        resp_messages = await messages_service.list_messages(session, "c-err", "u-err")
        assistant = next(m for m in resp_messages if m.role == "assistant")
        assert assistant.content_blocks == []
        assert assistant.run_error_code == "rate_limit"
        assert "限流" in assistant.run_error
        _forbidden_absent(assistant.run_error)


async def test_stream_graph_classifies_exceptions_into_failed_result(tmp_path: Path) -> None:
    """stream_graph 在图内异常时通过 classify_run_error 产出结构化失败终态。"""
    from app.agent.execution.contracts import ChatPrincipal
    from app.agent.execution.stream import stream_graph

    class BrokenGraph:
        """模拟执行中抛出 429 的 LangGraph。"""

        def get_graph(self) -> object:
            """返回包含单个占位节点的最小图结构。"""
            return type("G", (), {"nodes": {"model": None}})()

        async def astream(self, *args: object, **kwargs: object):
            request = httpx.Request("POST", "http://test.local/v1/chat/completions")
            raise openai.RateLimitError(
                "Too many requests.",
                response=httpx.Response(429, request=request),
                body=None,
            )
            yield  # pragma: no cover

    principal = ChatPrincipal("u", "c", tmp_path, tmp_path)
    outputs = [
        item async for item in stream_graph(BrokenGraph(), [], principal=principal, cfg=settings)  # type: ignore[arg-type]
    ]
    assert len(outputs) == 1
    assert outputs[0].status == "failed"
    assert outputs[0].error_code == "rate_limit"
    assert "限流" in outputs[0].error
