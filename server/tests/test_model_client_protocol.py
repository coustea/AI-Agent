"""llm.py 的 ModelGate 协议回归：上下文响应头、流式元数据、重试与结构化上下文溢出。"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import httpx2
import pytest
from langchain_core.exceptions import ContextOverflowError
from langchain_core.messages import AIMessage, HumanMessage

from app.agent.llm import (
    ModelGateError,
    ModelOutputTruncatedError,
    ReasoningChatOpenAI,
    _build_async_http_client,
    _build_http_timeout,
    close_model_client,
)


class _GatewayHandler(BaseHTTPRequestHandler):
    requests: list[dict[str, Any]] = []
    context = {"input_tokens": 123, "input_budget": 890, "context_window": 1000}
    flaky_remaining = 0

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _common_headers(self, content_type: str) -> None:
        self.send_header("Content-Type", content_type)
        for name in ("X-Run-ID", "X-Call-ID"):
            value = self.headers.get(name)
            if value is not None:
                self.send_header(name, value)
        self.send_header("X-ModelGate-Context", json.dumps(self.context, separators=(",", ":")))

    def _write_json(self, status: int, payload: dict[str, Any], *, common: bool) -> None:
        data = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        if common:
            self._common_headers("application/json")
        else:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        body = json.loads(raw.decode("utf-8"))
        self.__class__.requests.append({
            "path": self.path,
            "headers": {key.lower(): value for key, value in self.headers.items()},
            "body": body,
        })
        text = raw.decode("utf-8")
        if "unauth" in text:
            self._write_json(401, {
                "error": {"message": "Invalid API Key", "type": "invalid_request_error"},
            }, common=False)
            return
        if "missingmodel" in text:
            self._write_json(404, {
                "error": {"message": "model not found", "type": "invalid_request_error"},
            }, common=True)
            return
        if "flaky" in text and self.__class__.flaky_remaining > 0:
            self.__class__.flaky_remaining -= 1
            self._write_json(500, {
                "error": {"message": "temporary upstream error", "type": "internal_error"},
            }, common=True)
            return
        if "overflow" in raw.decode("utf-8"):
            payload = json.dumps({
                "error": {
                    "message": "input tokens 900 exceed input budget 890",
                    "type": "invalid_request_error",
                    "code": "context_length_exceeded",
                },
            }).encode("utf-8")
            self.send_response(400)
            self._common_headers("application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return

        if body.get("stream"):
            self.send_response(200)
            self._common_headers("text/event-stream")
            self.end_headers()
            finish_reason = "length" if "truncate" in raw.decode("utf-8") else "stop"
            frames = [
                {"id": "c1", "object": "chat.completion.chunk", "created": 1, "model": "demo",
                 "choices": [{"index": 0, "delta": {"role": "assistant", "content": "he"}, "finish_reason": None}]},
                {"id": "c1", "object": "chat.completion.chunk", "created": 1, "model": "demo",
                 "choices": [{"index": 0, "delta": {"content": "llo"}, "finish_reason": None}]},
                {"id": "c1", "object": "chat.completion.chunk", "created": 1, "model": "demo",
                 "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}]},
            ]
            for frame in frames:
                self.wfile.write(f"data: {json.dumps(frame)}\n\n".encode("utf-8"))
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
            return

        payload = json.dumps({
            "id": "c1",
            "object": "chat.completion",
            "created": 1,
            "model": "demo",
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": "ok"},
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 123, "completion_tokens": 4, "total_tokens": 127},
        }).encode("utf-8")
        self.send_response(200)
        self._common_headers("application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


@pytest.fixture()
def gateway_server() -> Any:
    """启动本机 HTTP 网关替身并隔离每次测试的请求记录。"""
    _GatewayHandler.requests = []
    _GatewayHandler.flaky_remaining = 0
    server = ThreadingHTTPServer(("127.0.0.1", 0), _GatewayHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1", _GatewayHandler
    finally:
        server.shutdown()
        thread.join(timeout=2)
        server.server_close()


def _client(
    base_url: str, *, streaming: bool, max_retries: int = 0,
    reasoning_mode: str = "off", record_usage: bool = True,
) -> tuple[ReasoningChatOpenAI, httpx2.AsyncClient]:
    transport = _build_async_http_client(base_url, _build_http_timeout(10.0))
    model = ReasoningChatOpenAI(
        model="demo",
        api_key="test-key",
        base_url=base_url,
        http_async_client=transport,
        streaming=streaming,
        model_source="src",
        reasoning_mode=reasoning_mode,
        record_usage=record_usage,
        max_retries=max_retries,
    )
    return model, transport


@pytest.mark.asyncio
async def test_nonstream_response_exposes_gateway_context_without_leaking_headers(gateway_server: Any) -> None:
    base_url, handler = gateway_server
    model, _ = _client(base_url, streaming=False)
    try:
        message = await model.ainvoke([HumanMessage(content="hello")])
    finally:
        await close_model_client(model)
    assert message.content == "ok"
    assert message.response_metadata["model_gate_context"] == handler.context
    assert "headers" not in message.response_metadata
    request = handler.requests[-1]
    assert request["path"] == "/v1/chat/completions"
    assert request["headers"].get("authorization") == "Bearer test-key"
    assert "max_output_tokens" not in request["body"]
    assert request["body"]["reasoning"] == "off"
    assert "context_window" not in request["body"]
    assert "llm_options" not in request["body"]
    assert "temperature" not in request["body"]
    assert request["headers"].get("x-call-id")
    assert "x-session-id" not in request["headers"]


@pytest.mark.asyncio
async def test_usage_off_request_skips_run_and_call_headers(gateway_server: Any) -> None:
    """不记账的视觉/摘要调用只带 X-Usage-Mode: off，不关联 Run 或物理 X-Call-ID。"""
    base_url, handler = gateway_server
    model, _ = _client(base_url, streaming=False, record_usage=False)
    try:
        message = await model.ainvoke([HumanMessage(content="hello")])
    finally:
        await close_model_client(model)
    assert message.content == "ok"
    headers = handler.requests[-1]["headers"]
    assert headers.get("x-usage-mode") == "off"
    assert "x-run-id" not in headers and "x-call-id" not in headers


@pytest.mark.asyncio
async def test_client_does_not_forward_provider_session_header(gateway_server: Any) -> None:
    """会话头属于网关内部渠道配置，客户端请求只携带统一字段与运行关联头。"""
    base_url, handler = gateway_server
    model, _ = _client(base_url, streaming=False)
    try:
        await model.ainvoke([HumanMessage(content="hello")])
    finally:
        await close_model_client(model)
    assert "x-session-id" not in handler.requests[-1]["headers"]


@pytest.mark.asyncio
async def test_stream_response_attaches_gateway_context_without_leaking_headers(gateway_server: Any) -> None:
    base_url, handler = gateway_server
    model, _ = _client(base_url, streaming=True)
    try:
        merged = None
        async for chunk in model.astream([HumanMessage(content="hello")]):
            merged = chunk if merged is None else merged + chunk
    finally:
        await close_model_client(model)
    assert merged is not None
    assert merged.content == "hello"
    assert merged.response_metadata["model_gate_context"] == handler.context
    assert "headers" not in merged.response_metadata
    assert [request["path"] for request in handler.requests] == ["/v1/chat/completions"]
    assert handler.requests[-1]["headers"].get("authorization") == "Bearer test-key"


@pytest.mark.asyncio
async def test_gateway_401_is_preserved_and_not_retried(gateway_server: Any) -> None:
    """鉴权失败时保留网关 401，不让成功响应专用的头校验覆盖原始错误。"""
    import openai

    base_url, handler = gateway_server
    model, _ = _client(base_url, streaming=False, max_retries=2)
    try:
        with pytest.raises(openai.AuthenticationError):
            await model.ainvoke([HumanMessage(content="unauth")])
    finally:
        await close_model_client(model)
    assert len(handler.requests) == 1


@pytest.mark.asyncio
async def test_missing_gateway_model_prompts_reselection(gateway_server: Any) -> None:
    """目录未命中的 404 转为提示重新选择的明确错误。"""
    base_url, handler = gateway_server
    model, _ = _client(base_url, streaming=False)
    try:
        with pytest.raises(ModelGateError, match="重新选择模型"):
            await model.ainvoke([HumanMessage(content="missingmodel")])
    finally:
        await close_model_client(model)
    assert len(handler.requests) == 1


@pytest.mark.asyncio
async def test_retry_uses_new_call_id_and_same_run_id(gateway_server: Any) -> None:
    """可重试的临时失败重放请求，每次物理尝试使用不同 X-Call-ID。"""
    from app.agent.llm import ACTIVE_RUN_ID

    base_url, handler = gateway_server
    handler.flaky_remaining = 1
    model, _ = _client(base_url, streaming=False, max_retries=1)
    run_token = ACTIVE_RUN_ID.set("run-retry")
    try:
        message = await model.ainvoke([HumanMessage(content="flaky")])
    finally:
        ACTIVE_RUN_ID.reset(run_token)
        await close_model_client(model)
    assert message.content == "ok"
    assert len(handler.requests) == 2
    call_ids = [request["headers"].get("x-call-id") for request in handler.requests]
    assert all(call_ids) and call_ids[0] != call_ids[1]
    assert {request["headers"].get("x-run-id") for request in handler.requests} == {"run-retry"}
    assert message.response_metadata["call_id"] == call_ids[-1]


def test_gateway_source_id_keeps_root_semantics() -> None:
    """SDK 基地址与根地址表示指向同一模型时生成相同来源标识。"""
    from app.agent.llm import _source_id

    assert _source_id("http://gateway.test/v1", "model-a") == _source_id("http://gateway.test", "model-a")
    assert _source_id("http://gateway.test/prefix/v1", "model-a") == _source_id(
        "http://gateway.test/prefix", "model-a"
    )


@pytest.mark.asyncio
async def test_stream_retry_uses_new_call_id_and_same_run_id(gateway_server: Any) -> None:
    """流式请求在收到响应前遇到 5xx 由 SDK 重放，每次物理尝试使用新的 X-Call-ID。"""
    from app.agent.llm import ACTIVE_RUN_ID

    base_url, handler = gateway_server
    handler.flaky_remaining = 1
    model, _ = _client(base_url, streaming=True, max_retries=1)
    run_token = ACTIVE_RUN_ID.set("run-stream-retry")
    try:
        merged = None
        async for chunk in model.astream([HumanMessage(content="flaky")]):
            merged = chunk if merged is None else merged + chunk
    finally:
        ACTIVE_RUN_ID.reset(run_token)
        await close_model_client(model)
    assert merged is not None and merged.content == "hello"
    assert len(handler.requests) == 2
    call_ids = [request["headers"].get("x-call-id") for request in handler.requests]
    assert all(call_ids) and call_ids[0] != call_ids[1]
    assert {request["headers"].get("x-run-id") for request in handler.requests} == {"run-stream-retry"}


@pytest.mark.asyncio
async def test_context_overflow_error_is_not_retried(gateway_server: Any) -> None:
    base_url, handler = gateway_server
    model, _ = _client(base_url, streaming=False, max_retries=2)
    try:
        with pytest.raises(ContextOverflowError) as exc_info:
            await model.ainvoke([HumanMessage(content="overflow")])
    finally:
        await close_model_client(model)
    assert "input budget" in str(exc_info.value)
    assert len(handler.requests) == 1


@pytest.mark.asyncio
async def test_stream_length_finish_raises_truncated_error(gateway_server: Any) -> None:
    base_url, handler = gateway_server
    model, _ = _client(base_url, streaming=True, max_retries=2)
    try:
        with pytest.raises(ModelOutputTruncatedError):
            async for _ in model.astream([HumanMessage(content="truncate")]):
                pass
    finally:
        await close_model_client(model)
    assert len(handler.requests) == 1


def test_reasoning_is_forwarded_only_for_current_turn_tool_continuation() -> None:
    model = ReasoningChatOpenAI(
        model="demo", api_key="k", base_url="http://127.0.0.1:9999/v1", model_source="src",
        reasoning_mode="off",
    )
    old_ai = HumanMessage(content="旧问题")
    old_tool_ai = AIMessage(
        content="",
        additional_kwargs={"reasoning_content": "old-think"},
        tool_calls=[{"id": "old", "name": "lookup", "args": {}}],
        response_metadata={"model_source": "src"},
    )
    current_user = HumanMessage(content="新问题")
    current_tool_ai = AIMessage(
        content="",
        additional_kwargs={"reasoning_content": "new-think"},
        tool_calls=[{"id": "new", "name": "lookup", "args": {}}],
        response_metadata={"model_source": "src"},
    )
    payload = model._get_request_payload([old_ai, old_tool_ai, current_user, current_tool_ai])
    assert "reasoning_content" not in payload["messages"][1]
    assert payload["messages"][3]["reasoning_content"] == "new-think"
