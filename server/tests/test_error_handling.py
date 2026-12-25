"""运行错误分类、历史消息 run_error 透传与 ModelGate 错误脱敏测试。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import patch

import httpx
import openai
import pytest
from langchain.agents.middleware.model_call_limit import ModelCallLimitExceededError
from langchain_core.exceptions import ContextOverflowError

from app.agent.execution.errors import classify_run_error
from app.agent.llm import ModelCapabilities, ModelGateError, ModelRuntime
from app.core.config import settings
from app.models import AgentRun, Message
from app.services import chat as chat_service
from app.services import models as model_service
from app.services.runs import RunService


def _forbidden_absent(message: str) -> None:
    """断言对外提示不包含底层异常类名、内部地址或日志标记。"""
    for token in ("http://", "OpenAI", "RateLimitError", "provider_request_id", "chunks_received", "底层原因"):
        assert token not in message


def test_classify_run_error_maps_operational_and_internal_errors() -> None:
    """各类异常均转换为清晰中文提示与稳定错误码，并区分预期外部故障与内部异常。"""
    request = httpx.Request("POST", "http://127.0.0.1:9998/v1/chat/completions")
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

    cat, msg, operational = classify_run_error(asyncio.TimeoutError())
    assert cat == "timeout" and operational is True
    assert "超时" in msg
    _forbidden_absent(msg)

    cat, msg, operational = classify_run_error(
        ModelCallLimitExceededError(thread_limit=200, run_limit=200, thread_count=0, run_count=200)
    )
    assert cat == "call_limit" and operational is True
    assert "200" in msg
    _forbidden_absent(msg)

    cat, msg, operational = classify_run_error(ModelGateError("模型 foo 已不在可用目录中，请重新选择模型"))
    assert cat == "model_gate" and operational is True
    assert "foo" in msg
    _forbidden_absent(msg)

    cat, msg, operational = classify_run_error(RuntimeError("secret database crash"))
    assert cat == "internal_error" and operational is False
    assert "secret database crash" not in msg


async def test_model_service_request_sanitizes_gateway_errors() -> None:
    """ModelGate HTTP 与网络错误对调用方返回中文友好提示，不泄露内部地址与响应体。"""
    def fail_connect(request: httpx.Request) -> httpx.Response:
        """模拟连接网关失败。"""
        raise httpx.ConnectError("Connection refused to http://127.0.0.1:9998", request=request)

    def fail_502(request: httpx.Request) -> httpx.Response:
        """模拟网关返回 502 及敏感响应体。"""
        return httpx.Response(502, text="secret upstream trace", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(fail_connect)) as client:
        with patch("app.services.models.gateway_http_client", return_value=client):
            with pytest.raises(ModelGateError) as exc_info:
                await model_service._request("mg_test", "GET", "models")
    assert "127.0.0.1" not in str(exc_info.value)
    assert "连接失败" in str(exc_info.value)

    async with httpx.AsyncClient(transport=httpx.MockTransport(fail_502)) as client:
        with patch("app.services.models.gateway_http_client", return_value=client):
            with pytest.raises(ModelGateError) as exc_info:
                await model_service._request("mg_test", "GET", "models")
    assert "secret upstream trace" not in str(exc_info.value)
    assert "暂时不可用" in str(exc_info.value)


async def test_account_resolve_api_key_sanitizes_gateway_errors(
    test_engine: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """默认 Key 接口的连接与 HTTP 错误均返回脱敏中文提示，不泄露内部地址或响应体。"""
    import httpx
    from app.core.database import session_scope
    from app.models import User
    from app.services import account as account_service

    async with session_scope() as session:
        user = User(
            email="sanitize@example.com", username="Sanitize", password_hash="x", status=1,
        )
        session.add(user)
        await session.flush()
        user_id = user.id

    def fail_connect(request: httpx.Request) -> httpx.Response:
        """模拟默认 Key 接口连接异常。"""
        raise httpx.ConnectError("Connection refused to http://127.0.0.1:9998", request=request)

    def fail_500(request: httpx.Request) -> httpx.Response:
        """模拟默认 Key 接口返回 500 及内部错误正文。"""
        return httpx.Response(500, text="internal secret stack", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(fail_connect)) as client:
        monkeypatch.setattr(account_service, "gateway_http_client", lambda: client)
        with pytest.raises(ModelGateError) as exc_info:
            await account_service.resolve_user_api_key(user_id)
    assert "127.0.0.1" not in str(exc_info.value)
    assert "连接失败" in str(exc_info.value)

    async with httpx.AsyncClient(transport=httpx.MockTransport(fail_500)) as client:
        monkeypatch.setattr(account_service, "gateway_http_client", lambda: client)
        with pytest.raises(ModelGateError) as exc_info:
            await account_service.resolve_user_api_key(user_id)
    assert "internal secret stack" not in str(exc_info.value)
    assert "暂时不可用" in str(exc_info.value)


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
        """模拟触发 429 限流的 Agent。"""

        cfg = settings
        enabled = True

        async def stream_run(self, *args: object, **kwargs: object):
            request = httpx.Request("POST", "http://127.0.0.1:9998/v1/chat/completions")
            raise openai.RateLimitError(
                "Too many requests.",
                response=httpx.Response(429, request=request, headers={"x-request-id": "req-run-429"}),
                body=None,
            )
            yield  # pragma: no cover

    runtime = ModelRuntime(
        model="deepseek/test",
        api_key="mg_test",
        catalog={
            "deepseek/test": ModelCapabilities(
                vision=True,
                context_window=128000,
                max_output_tokens=4096,
                input_budget=100000,
            ),
        },
    )

    async def fake_runtime(user_id: str) -> ModelRuntime:
        return runtime

    service = RunService(agent=FailingAgent(), runtime_for=fake_runtime)  # type: ignore[arg-type]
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
        assert msg_rows[0].content == ""

        resp_messages = await chat_service.list_messages(session, "c-err", "u-err")
        assistant = next(m for m in resp_messages if m.role == "assistant")
        assert assistant.content == ""
        assert assistant.run_error_code == "rate_limit"
        assert "限流" in assistant.run_error
        _forbidden_absent(assistant.run_error)


async def test_stream_graph_propagates_exceptions_to_run_service(tmp_path: Path) -> None:
    """stream_graph 不吞掉图内普通异常，让 RunService 统一分类、落盘 error_code 并记录日志。"""
    from app.agent.execution.contracts import ChatPrincipal
    from app.agent.execution.stream import stream_graph

    class BrokenGraph:
        """模拟执行中抛出 429 的 LangGraph。"""

        def get_graph(self) -> object:
            """返回包含单个占位节点的最小图结构。"""
            return type("G", (), {"nodes": {"model": None}})()

        async def astream(self, *args: object, **kwargs: object):
            request = httpx.Request("POST", "http://127.0.0.1:9998/v1/chat/completions")
            raise openai.RateLimitError(
                "Too many requests.",
                response=httpx.Response(429, request=request),
                body=None,
            )
            yield  # pragma: no cover

    principal = ChatPrincipal("u", "c", tmp_path, tmp_path)
    with pytest.raises(openai.RateLimitError):
        async for _ in stream_graph(BrokenGraph(), [], principal=principal, cfg=settings):  # type: ignore[arg-type]
            pass
