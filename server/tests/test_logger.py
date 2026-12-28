"""Loguru 全局日志初始化、标准库接管与未捕获异常落盘测试。"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient
from loguru import logger

from app.core.config import LoggingSettings, settings
from app.core.logger import error_reason, redact_log, setup_logger
from app.main import create_app


def _make_test_app(tmp_path: Path) -> Any:
    """使用临时目录和无状态 Agent 替身装配测试 FastAPI 应用。"""
    agent = _DisabledAgent()
    cfg = replace(
        settings,
        chat_workspace_dir=tmp_path / "chat",
        memory_dir=tmp_path / "memory",
        personal_kb_dir=tmp_path / "knowledge",
    )
    agent.cfg = cfg
    with patch("app.main.settings", cfg), patch("app.main.TutorAgent", return_value=agent):
        return create_app()


@pytest.fixture(autouse=True)
def _restore_loguru() -> Iterator[None]:
    """测试结束后移除临时文件 sink，防止后台写入线程残留。"""
    yield
    logger.complete()
    logger.remove()


def test_setup_logger_writes_file_and_is_idempotent(tmp_path: Path) -> None:
    """重复调用 setup_logger 保持幂等，消息仅落盘一次且队列可完整冲洗。"""
    cfg = LoggingSettings(level="INFO", rotation="00:00", retention="7 days")
    log_file = setup_logger(tmp_path, cfg, enqueue=True)
    log_file_second = setup_logger(tmp_path, cfg, enqueue=True)

    assert log_file == log_file_second == (tmp_path / "app.log").resolve()

    logger.debug("这条调试日志不应出现")
    logger.info("测试日志落盘 token_check=ok")
    logger.complete()

    text = log_file.read_text(encoding="utf-8")
    assert "这条调试日志不应出现" not in text
    assert text.count("测试日志落盘 token_check=ok") == 1


def test_setup_logger_intercepts_uvicorn_and_suppresses_noisy_libs(tmp_path: Path) -> None:
    """Uvicorn 标准库日志被单次接管至 app.log，且高频第三方 HTTP 库 INFO 噪音被抑制。"""
    cfg = LoggingSettings(level="DEBUG", rotation="00:00", retention="7 days")
    log_file = setup_logger(tmp_path, cfg, enqueue=False)

    # 模拟 Uvicorn 预置自有 handler 与 propagate=False 后再被 setup_logger 接管
    access_logger = logging.getLogger("uvicorn.access")
    access_logger.addHandler(logging.NullHandler())
    access_logger.propagate = False
    setup_logger(tmp_path, cfg, enqueue=False)

    access_logger.info("GET /healthz 200")
    logging.getLogger("httpx").info("noisy http request")
    logging.getLogger("httpx").warning("httpx real warning")

    text = log_file.read_text(encoding="utf-8")
    assert "GET /healthz 200" not in text
    assert "noisy http request" not in text
    assert text.count("httpx real warning") == 1


class _DisabledAgent:
    """仅用于构造测试应用的最小无状态 Agent 替身。"""

    enabled = False

    async def resolve_model_spec(self, user_id: str) -> Any:
        """模拟活动模型解析入口；测试应用装配只需方法存在。"""
        return None


@pytest.mark.asyncio
async def test_unhandled_exception_logged_without_leaking_details(tmp_path: Path) -> None:
    """全局未捕获异常处理器应将堆栈写入 app.log，同时对外仅返回脱敏 500 信封。"""
    cfg = LoggingSettings(level="INFO", rotation="00:00", retention="7 days")
    log_file = setup_logger(tmp_path, cfg, enqueue=False)

    application = _make_test_app(tmp_path)

    @application.get("/boom-test")
    async def _boom() -> dict[str, Any]:
        """触发未捕获异常的测试路由。"""
        raise RuntimeError("secret-internal-failure")

    transport = ASGITransport(app=application, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.get("/boom-test")

    assert resp.status_code == 500
    body = resp.json()
    assert body["code"] == 50000
    assert "secret-internal-failure" not in body["message"]

    text = log_file.read_text(encoding="utf-8")
    assert "HTTP 处理失败 status=not_sent" in text
    assert "secret-internal-failure" in text


@pytest.mark.parametrize("grouped", [False, True])
def test_error_reason_keeps_causes_and_empty_messages(grouped: bool) -> None:
    """原因摘要保留底层连接故障和异常组，空异常有明确说明。"""
    try:
        try:
            raise ConnectionRefusedError("数据库连接被拒绝 password=private")
        except ConnectionRefusedError as cause:
            raise RuntimeError("查询未完成") from cause
    except RuntimeError as exc:
        error = ExceptionGroup("并行操作", [exc, TimeoutError()]) if grouped else exc
        reason = error_reason(error)
    assert "数据库连接被拒绝" in reason and "查询未完成" in reason
    assert "password=private" in reason
    if grouped:
        assert "TimeoutError: 底层未提供详细消息" in reason


def test_error_reason_unwraps_httpcore_args_and_request_url() -> None:
    """连接失败无 response 时保留 request.url，并解包 httpcore2 抹掉 __cause__ 后留在 args[0] 的根因。"""
    import anyio
    import httpcore2
    import httpx2
    import openai

    request = httpx2.Request("POST", "https://integrate.api.nvidia.com/v1/chat/completions")
    try:
        try:
            # 模拟 httpcore2 连接池 `raise exc from None` 后仅在 args[0] 保留 EndOfStream。
            pool_err = httpcore2.ConnectError(anyio.EndOfStream())
            raise pool_err from None
        except httpcore2.ConnectError as core_err:
            try:
                raise httpx2.ConnectError(str(core_err)) from core_err
            except httpx2.ConnectError as httpx_err:
                raise openai.APIConnectionError(request=request) from httpx_err
    except openai.APIConnectionError as exc:
        reason = error_reason(exc)

    assert "url=https://integrate.api.nvidia.com/v1/chat/completions" in reason
    assert "EndOfStream" in reason


def test_provider_error_keeps_response_metadata() -> None:
    """模型错误摘要保留供应商状态码、请求标识和真实请求地址。"""
    import httpx
    import openai

    request = httpx.Request("POST", "http://provider.test/v1/chat/completions")
    response = httpx.Response(500, request=request, headers={"x-request-id": "upstream-123"})
    error = openai.InternalServerError("image input is not supported; provide mmproj", response=response, body=None)
    reason = error_reason(error)
    assert "status_code=500" in reason and "provider_request_id=upstream-123" in reason
    assert "url=http://provider.test/v1/chat/completions" in reason and "mmproj" in reason


@pytest.mark.parametrize("value", [
    'api_key="private-key"', "password='private-password'", '"access_token": "private-token"',
    "Incorrect API key provided: private-key",
    "Authorization: Bearer private-bearer", "https://name:private-pass@provider.test/v1",
    "data:image/png;base64,cHJpdmF0ZQ==", '"base64": "private-image"',
    "Authorization: Basic private-basic", "https://provider.test/image?X-Amz-Signature=private-signature",
    "curl --api-key private-key https://provider.test",
])
def test_sensitive_values_are_redacted(value: str) -> None:
    """常见凭据、连接串和内联图片不会随完整异常写入日志。"""
    assert "private" not in redact_log(value)
    assert "cHJpdmF0ZQ" not in redact_log(value)


async def test_http_failure_identity_validation_and_concurrency(tmp_path: Path) -> None:
    """并发 HTTP 的请求标识隔离；校验日志只包含字段位置，不记录请求体。"""
    import asyncio

    from fastapi import Body

    path = setup_logger(tmp_path, settings.logging, enqueue=False)
    application = _make_test_app(tmp_path)

    @application.post("/check/{tag}")
    async def check(tag: str, value: int = Body()) -> dict[str, Any]:
        """在线程中记录路由标识，验证上下文跨协程与线程传递。"""
        await asyncio.to_thread(logger.info, "路由执行 tag={}", tag)
        return {"value": value}

    async with AsyncClient(transport=ASGITransport(app=application), base_url="http://test") as client:
        first, second = await asyncio.gather(client.post("/check/first", json=1), client.post("/check/second", json=2))
        invalid = await client.post("/check/invalid", json="private-request-body")
        denied = await client.get("/api/v1/conversations")
    first_id, second_id = first.headers["X-Request-ID"], second.headers["X-Request-ID"]
    assert first_id != second_id
    text = path.read_text()
    for tag, request_id in (("first", first_id), ("second", second_id)):
        line = next(line for line in text.splitlines() if f"路由执行 tag={tag}" in line)
        assert request_id in line
    assert invalid.status_code == 400 and denied.status_code == 401
    assert "fields=[('body',)]" in text
    assert "private-request-body" not in text
    assert denied.headers["X-Request-ID"] in text and "未登录或缺少认证凭据" in text


async def test_background_run_inherits_log_identity(
    test_engine: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """实际后台任务的附件与线程日志继承启动请求、会话和运行标识。"""
    import asyncio

    from app.agent.execution import history as history_module

    from tests.conftest import make_test_client
    from tests.test_chat_api_sse import ScriptAgent, login

    path = setup_logger(tmp_path / "logs", settings.logging, enqueue=False)
    original = history_module._build_human_message

    async def prepare(*args: Any, **kwargs: Any) -> Any:
        """在真实上下文准备调用中发出跨线程日志。"""
        await asyncio.to_thread(logger.info, "附件阶段线程探针")
        return await original(*args, **kwargs)

    monkeypatch.setattr(history_module, "_build_human_message", prepare)
    async with make_test_client(agent=ScriptAgent(), workspace_root=tmp_path / "work", memory_root=tmp_path / "memory") as client:
        headers = await login(client)
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        response = await client.post(f"/api/v1/conversations/{conv}/runs", headers=headers, json={'action': 'send', 'content': [{'type': 'text', 'text': "测试日志"}], 'reasoning': 'off'})
        run_id = response.json()["data"]["id"]
        await client.get(f"/api/v1/runs/{run_id}/events", headers=headers)
    line = next(line for line in path.read_text().splitlines() if "附件阶段线程探针" in line)
    assert conv in line and f"run_id={run_id}" in line
    assert response.headers["X-Request-ID"] in line


def test_converted_tool_failure_keeps_original_exception(tmp_path: Path) -> None:
    """被官方工具错误边界转换的异常仍有完整原因、堆栈和工具调用标识。"""
    from langchain.agents.middleware.types import ToolCallRequest
    from langchain_core.tools import ToolException

    from app.agent.execution.errors import format_tool_error

    path = setup_logger(tmp_path, settings.logging, enqueue=False)
    request = ToolCallRequest(tool_call={"name": "review", "id": "review-call", "args": {}},
                              tool=None, state={}, runtime=None)
    try:
        try:
            raise ConnectionRefusedError("连接被拒绝 " + "x" * 900 + " 根因末尾")
        except ConnectionRefusedError as cause:
            raise ToolException("视觉模型不可用") from cause
    except ToolException as exc:
        result = format_tool_error(exc, request)
    text = path.read_text()
    assert "视觉模型不可用" in result
    assert "根因末尾" in text and "call_id=review-call" in text
    assert "Traceback (most recent call last)" in text and "direct cause" in text


async def test_database_error_hides_bound_conversation_content(tmp_path: Path) -> None:
    """数据库异常保留 SQL 与驱动原因，绑定的对话正文不进入异常或日志。"""
    from sqlalchemy import text
    from sqlalchemy.exc import SQLAlchemyError

    from app.core.database import _create_engine

    path = setup_logger(tmp_path / "logs", settings.logging, enqueue=False)
    engine = _create_engine(f"sqlite+aiosqlite:///{tmp_path / 'logging.sqlite'}")
    parameters = {"body": "private-conversation-content"}
    try:
        async with engine.connect() as connection:
            try:
                await connection.execute(text("INSERT INTO missing_table (body) VALUES (:body)"), parameters)
            except SQLAlchemyError as exc:
                logger.opt(exception=exc).error("数据库写入失败；原因：{}", error_reason(exc))
                assert "private-conversation-content" not in str(exc)
            else:
                pytest.fail("expected missing table failure")
    finally:
        await engine.dispose()
    logged = path.read_text()
    assert "no such table" in logged and "missing_table" in logged
    assert "private-conversation-content" not in logged


async def test_real_http_logs_once_and_keeps_stream_status(tmp_path: Path) -> None:
    """真实服务器只记录一份堆栈，流已开始时保留 200 并标记未完成。"""
    import asyncio
    import socket

    import httpx
    import uvicorn
    from fastapi import HTTPException
    from fastapi.responses import StreamingResponse
    from collections.abc import AsyncIterator

    path = setup_logger(tmp_path, settings.logging, enqueue=False)
    application = _make_test_app(tmp_path)

    @application.get("/audit-handled")
    async def handled() -> None:
        """返回预期客户端错误。"""
        raise HTTPException(400, "invalid test input")

    @application.get("/audit-boom")
    async def boom() -> None:
        """在响应开始前失败。"""
        raise RuntimeError("audit request failure")

    @application.get("/audit-stream")
    async def stream() -> StreamingResponse:
        """在响应开始后触发真实流式传输失败。"""
        async def chunks() -> AsyncIterator[bytes]:
            """先发送正文，再模拟上游断流。"""
            yield b"initial body\n"
            await asyncio.sleep(.01)
            raise RuntimeError("audit stream failure")
        return StreamingResponse(chunks())

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(application, lifespan="off", log_config=None))
    serving = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        async with asyncio.timeout(5):
            while not server.started:
                if serving.done():
                    await serving
                await asyncio.sleep(.01)
        async with AsyncClient(base_url=f"http://127.0.0.1:{sock.getsockname()[1]}") as client:
            invalid = await client.get("/audit-handled")
            boom_response = await client.get("/audit-boom", headers={"Origin": "http://localhost:5173"})
            assert invalid.status_code == 400 and boom_response.status_code == 500
            assert "X-Request-ID" in boom_response.headers["access-control-expose-headers"]
            try:
                async with client.stream("GET", "/audit-stream") as response:
                    assert response.status_code == 200
                    stream_id = response.headers["X-Request-ID"]
                    await response.aread()
            except httpx.RemoteProtocolError:
                pass
    finally:
        server.should_exit = True
        await asyncio.wait_for(serving, timeout=5)
        sock.close()
    text = path.read_text()
    assert text.count("Traceback (most recent call last)") == 2
    assert "Exception in ASGI application" not in text
    assert "返回 HTTP 500" not in text
    invalid_lines = [line for line in text.splitlines() if invalid.headers["X-Request-ID"] in line]
    assert len(invalid_lines) == 1 and "status=400" in invalid_lines[0]
    stream_end = next(line for line in text.splitlines() if "HTTP 结束" in line and stream_id in line)
    assert "status=200" in stream_end and "response_complete=False" in stream_end


def test_wrapped_failure_has_one_stack_and_stable_error_id(tmp_path: Path) -> None:
    """同一异常传播时引用原始故障，独立异常仍保留自己的堆栈。"""
    from app.core.logger import log_exception

    path = setup_logger(tmp_path, settings.logging, enqueue=False)
    try:
        try:
            raise ConnectionRefusedError("audit underlying failure")
        except ConnectionRefusedError as exc:
            original_id = log_exception(exc, "物理调用失败", level="WARNING", call_id="first")
            raise RuntimeError("audit wrapper failure") from exc
    except RuntimeError as exc:
        propagated_id = log_exception(exc, "运行结束，引用底层故障", call_id="outer")
    assert original_id == propagated_id
    assert path.read_text().count("Traceback (most recent call last)") == 1
    try:
        raise ValueError("audit separate failure")
    except ValueError as exc:
        separate_id = log_exception(exc, "独立故障")
    assert separate_id != original_id
    assert path.read_text().count("Traceback (most recent call last)") == 2


def test_filtered_warning_does_not_hide_final_failure(tmp_path: Path) -> None:
    """ERROR 级别配置下，未输出的重试警告不会让最终异常丢失堆栈。"""
    from app.core.logger import log_exception

    path = setup_logger(tmp_path, LoggingSettings(level="ERROR", rotation="00:00", retention="7 days"), enqueue=False)
    try:
        raise ConnectionError("audit filtered failure")
    except ConnectionError as exc:
        log_exception(exc, "重试中", level="WARNING")
        log_exception(exc, "重试耗尽")
    text = path.read_text()
    assert "重试中" not in text
    assert "audit filtered failure" in text and "Traceback (most recent call last)" in text


def test_configuration_failure_uses_redacted_bootstrap_log() -> None:
    """配置加载前的启动失败也保留堆栈，退出时不再重复打印未脱敏异常。"""
    import subprocess
    import sys

    script = '''import builtins
import runpy
from unittest.mock import patch
original = builtins.__import__
def load(name, *args, **kwargs):
    if name == "app.core.config":
        raise RuntimeError("configuration failed api_key=private-bootstrap-token")
    return original(name, *args, **kwargs)
with patch("builtins.__import__", load):
    runpy.run_module("app.main", run_name="__main__")
'''
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=15)
    assert result.returncode == 1
    assert "应用装配失败" in result.stderr and "[redacted]" in result.stderr
    assert "private-bootstrap-token" not in result.stderr
    assert result.stderr.count("Traceback (most recent call last)") == 1


def test_error_reason_deduplicates_identical_wrapped_exception() -> None:
    """外层封装异常与底层异常消息和元数据完全一致时，日志原因不重复拼接第二份。"""
    import httpx
    import openai

    from app.core.logger import extract_error_meta

    request = httpx.Request("POST", "http://127.0.0.1:9998/v1/chat/completions")
    response = httpx.Response(429, request=request, headers={"x-request-id": "req-dup-1"})
    inner = openai.RateLimitError("Too many requests.", response=response, body=None)

    class WrappedRateLimitError(RuntimeError):
        """模拟上层框架重新包装但保留相同消息与元数据的限流异常。"""

    outer = WrappedRateLimitError(str(inner))
    outer.status_code = 429  # type: ignore[attr-defined]
    outer.request_id = "req-dup-1"  # type: ignore[attr-defined]
    outer.response = response  # type: ignore[attr-defined]
    outer.call_id = "call-123"  # type: ignore[attr-defined]
    try:
        try:
            raise inner
        except openai.RateLimitError as cause:
            raise outer from cause
    except WrappedRateLimitError as exc:
        reason = error_reason(exc)
        meta = extract_error_meta(exc)

    assert reason.count("Too many requests.") == 1
    assert "；底层原因：" not in reason
    assert meta["error_type"] == "WrappedRateLimitError"
    assert meta["status_code"] == 429
    assert meta["provider_request_id"] == "req-dup-1"
    assert meta["call_id"] == "call-123"
    assert meta["url"] == "http://127.0.0.1:9998/v1/chat/completions"


def test_log_exception_can_suppress_traceback_for_operational_errors(tmp_path: Path) -> None:
    """预期外部故障关闭堆栈后，日志文件仍记录 error_id 与结构化诊断标签。"""
    import httpx
    import openai

    from app.core.logger import log_exception

    path = setup_logger(tmp_path, settings.logging, enqueue=False)
    request = httpx.Request("POST", "http://127.0.0.1:9998/v1/chat/completions")
    response = httpx.Response(429, request=request, headers={"x-request-id": "req-op-1"})
    exc = openai.RateLimitError("Too many requests.", response=response, body=None)

    error_id = log_exception(
        exc,
        "对话执行终止 category={} model={}；原因：{}",
        "rate_limit",
        "deepseek/test",
        error_reason(exc),
        include_traceback=False,
        category="rate_limit",
        model="deepseek/test",
    )
    text = path.read_text(encoding="utf-8")
    assert "Traceback (most recent call last)" not in text
    assert f"error_id={error_id}" in text
    assert "category=rate_limit" in text
    assert "model=deepseek/test" in text
    assert "status_code=429" in text
    assert "provider_request_id=req-op-1" in text
