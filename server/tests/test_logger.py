"""Loguru 全局日志初始化、标准库接管与未捕获异常落盘测试。"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from langchain_core.tools import BaseTool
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


def test_agent_layout_and_full_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """终端使用短标识，文件保留完整身份，两者均脱敏并保留异常链。"""
    from app.agent.harness.middleware.trace import _TraceEmitter
    from app.agent.runtime.contracts import ChatPrincipal

    path = setup_logger(
        tmp_path, LoggingSettings(level="INFO", rotation="00:00", retention="7 days"), enqueue=False
    )
    emitter = _TraceEmitter(
        "tutor",
        principal=ChatPrincipal("user-1", "conv-1", tmp_path, tmp_path),
    )
    with logger.contextualize(user_id="user-1", conversation_id="conv-1", run_id="40745fb2-full"):
        emitter.log(
            "开始",
            '参数：command=echo {"中文": 1}',
            phase="tool",
            name="execute",
            call_id="call_4de84fa8-full",
        )
        try:
            try:
                raise ConnectionRefusedError("连接被拒绝 password=private")
            except ConnectionRefusedError as exc:
                raise RuntimeError("模型请求未完成") from exc
        except RuntimeError as exc:
            logger.opt(exception=exc).error("模型请求终止；原因：{}", error_reason(exc))
    logger.complete()
    terminal = capsys.readouterr().err
    file_text = path.read_text()
    for text in (terminal, file_text):
        assert 'echo {"中文": 1}' in text
        assert "连接被拒绝" in text and "password=[redacted]" in text
        assert "password=private" not in text
        assert "Traceback (most recent call last)" in text
    assert "[40745fb2][tutor][4de84fa8] execute 开始" in terminal
    assert "user_id=" not in terminal and "conversation_id=" not in terminal
    assert "agent=tutor" in file_text and "tool=execute" in file_text
    assert "user_id=user-1" in file_text and "conversation_id=conv-1" in file_text
    assert "call_id=call_4de84fa8-full" in file_text
    assert "Traceback (most recent call last)" in file_text
    assert "direct cause" in file_text
    assert "\x1b[" not in file_text


@pytest.mark.asyncio
async def test_concurrent_trace_logs_keep_session_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """交错会话的结构化身份独立，参数脱敏且成功日志不重复输出正文。"""
    import asyncio

    from langchain.agents.middleware.types import ToolCallRequest
    from langchain_core.messages import ToolMessage

    from app.agent.harness import metrics as metrics_module
    from app.agent.harness.middleware import trace as module
    from app.agent.runtime.contracts import ChatPrincipal

    path = setup_logger(
        tmp_path, LoggingSettings(level="INFO", rotation="00:00", retention="7 days"), enqueue=False
    )
    frames: list[dict[str, Any]] = []
    records: list[dict[str, Any]] = []
    monkeypatch.setattr(metrics_module, "get_stream_writer", lambda: frames.append)
    monkeypatch.setattr(module, "get_config", lambda: {"metadata": {}})

    def capture(message: Any) -> None:
        """捕获经过全局格式化的完整单条记录，核对并发会话内容。"""
        records.append(message.record)

    async def run(user: str, conv: str) -> None:
        """交错进入独立调用作用域。"""
        trace = module.ToolTraceMiddleware(
            "worker",
            principal=ChatPrincipal(user, conv, tmp_path / conv, tmp_path / user),
        )

        async def handle(request: ToolCallRequest) -> ToolMessage:
            """模拟两条命令交错返回，不执行真实 Bash。"""
            await asyncio.sleep(0.001)
            return ToolMessage(
                content=f'输出 {conv} {{"中文": true}}', tool_call_id="call_" + conv, name="execute"
            )

        await trace.awrap_tool_call(
            ToolCallRequest(
                tool_call={
                    "name": "execute",
                    "id": "call_" + conv,
                    "args": {"command": f"echo {conv} password=private"},
                },
                tool=None,
                state={},
                runtime=None,
            ),
            handle,
        )

    sink = logger.add(capture)
    try:
        await asyncio.gather(run("u1", "c1"), run("u2", "c2"))
    finally:
        logger.remove(sink)
    text = path.read_text()
    assert text.count("user_id=u1 · conversation_id=c1") == 2
    assert text.count("user_id=u2 · conversation_id=c2") == 2
    assert "user_id=u1 · conversation_id=c2" not in text
    assert "call_id=call_c1" in text and "call_id=call_c2" in text
    assert "password=private" not in text
    for conv in ("c1", "c2"):
        start, end = [frame for frame in frames if frame["call_id"] == "call_" + conv]
        start_record = next(
            record["message"]
            for record in records
            if record["extra"]["conversation_id"] == conv
            and record["extra"]["action"] == "开始"
        )
        terminal = next(
            record["message"]
            for record in records
            if record["extra"]["conversation_id"] == conv
            and record["extra"]["action"].startswith("完成")
        )
        assert terminal.startswith("execute 完成 ")
        assert f"echo {conv} password=[redacted]" in start_record
        assert "argument_keys=" not in start_record and "output_chars=" not in terminal
        assert end["result"] in terminal and module.duration(end["elapsed_ms"]) in terminal
        assert ("c2" if conv == "c1" else "c1") not in terminal


@pytest.mark.parametrize(
    ("name", "call_id", "args", "failed"),
    [
        ("read_file", "call_4de84fa8-full", {"file_path": "src/main.py", "offset": 0, "limit": 200}, False),
        ("grep", "call_2234008d-full", {"pattern": "build_chat_model", "path": "server/app"}, False),
        ("execute", "call_372e5ddc-full", {"command": "python check.py", "timeout": 60}, True),
    ],
)
async def test_tool_console_layout_and_file_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    name: str, call_id: str, args: dict[str, Any], failed: bool,
) -> None:
    """真实日志出口展示工具名、实际参数和错误摘要，并保留文件关联与原始事件。"""
    from langchain.agents.middleware.types import ToolCallRequest
    from langchain_core.messages import ToolMessage

    from app.agent.harness import metrics as metrics_module
    from app.agent.harness.middleware import trace as module
    from app.agent.runtime.contracts import ChatPrincipal

    path = setup_logger(tmp_path, settings.logging, enqueue=False)
    frames: list[dict[str, Any]] = []
    clock = [1.0]
    monkeypatch.setattr(metrics_module, "get_stream_writer", lambda: frames.append)
    monkeypatch.setattr(module, "get_config", lambda: {"metadata": {"lc_subagent_tool_call_id": "parent-full"}})
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    trace = module.ToolTraceMiddleware(
        "tutor", principal=ChatPrincipal("user-full", "conv-full", tmp_path, tmp_path),
    )

    async def handle(request: ToolCallRequest) -> ToolMessage:
        """返回确定耗时的成功或带退出码的失败回执。"""
        clock[0] = 1.01
        return ToolMessage(
            content="检查失败 password=private" if failed else "成功正文不进入日志",
            tool_call_id=call_id, name=name, status="error" if failed else "success",
            artifact={"exit_code": 1} if failed else None,
        )

    with logger.contextualize(run_id="40745fb2-full", request_id="request-full"):
        await trace.awrap_tool_call(
            ToolCallRequest(tool_call={"name": name, "id": call_id, "args": args}, tool=None, state={}, runtime=None),
            handle,
        )
    terminal = capsys.readouterr().err
    lines = terminal.splitlines()
    short_call = call_id.removeprefix("call_")[:8]
    prefix = f"[40745fb2][tutor][{short_call}]"
    assert re.match(r"\d{2}:\d{2}:\d{2} INFO ", lines[0])
    assert f"{prefix} {name} 开始 · args=" in lines[0]
    assert json.loads(lines[0].split("args=", 1)[1]) == args
    assert f"{prefix} {name} {'失败' if failed else '完成'} 10 ms · " in lines[1]
    assert "args=" not in lines[1]
    if failed:
        assert " WARN " in lines[1] and "exit_code=1" in lines[1]
        assert "检查失败 password=[redacted]" in lines[1]
        assert "成功正文不进入日志" not in terminal
    else:
        assert "成功正文不进入日志" in lines[1]
    assert "password=private" not in terminal
    assert "user_id=" not in terminal and "output_chars=" not in terminal
    file_text = path.read_text()
    assert "run_id=40745fb2-full" in file_text and f"call_id={call_id}" in file_text
    assert "parent_call_id=parent-full" in file_text and "user_id=user-full" in file_text
    assert "app.agent.harness.middleware.trace" in file_text
    assert frames[0]["args"] == args and frames[-1]["elapsed_ms"] == 10
    assert frames[-1]["state"] == ("failed" if failed else "completed")


@pytest.mark.parametrize(
    "args",
    [
        {"command": 'curl --api-key "private" https://example.test'},
        {"command": 'echo password="private"'},
        {"nested": {"api-key": "private", "password": "private"}},
    ],
)
def test_tool_args_redaction_preserves_json(args: dict[str, Any]) -> None:
    """工具参数经 compact_tool_args 与日志脱敏处理后不泄露凭据且仍为合法 JSON。"""
    from app.agent.harness.context.messages import compact_tool_args

    text = json.dumps(compact_tool_args(args, text_limit=300), ensure_ascii=False)
    assert "private" not in text and "[redacted]" in text
    assert redact_log(text) == text
    assert isinstance(json.loads(text), dict)


def test_tool_args_truncate_after_redaction() -> None:
    """长正文经 compact 截断且脱敏后不泄露凭据与内联图片，源参数不变。"""
    from app.agent.harness.middleware.trace import compact

    args = {"content": "正文" * 400 + " password=private", "image_url": "data:image/png;base64,cHJpdmF0ZQ=="}
    text = compact(redact_log(json.dumps(args, ensure_ascii=False)), 300)
    assert "…" in text and "private" not in text and "cHJpdmF0ZQ" not in text
    assert args["content"].endswith("password=private")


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


async def test_trace_keeps_long_failure_and_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """单次调用日志完整保留长错误尾部、调用 ID 和源码堆栈，进度文案仍有界。"""
    from app.agent.harness import metrics as metrics_module
    from app.agent.harness.middleware import trace as module
    from app.agent.runtime.contracts import ChatPrincipal

    path = setup_logger(tmp_path, settings.logging, enqueue=False)
    frames: list[dict[str, Any]] = []
    monkeypatch.setattr(metrics_module, "get_stream_writer", lambda: frames.append)
    monkeypatch.setattr(module, "get_config", lambda: {"metadata": {}})
    emitter = module._TraceEmitter(
        "worker", principal=ChatPrincipal("full-user-id", "full-conversation-id", tmp_path, tmp_path),
    )
    reason = "上游失败 " + "x" * 1500 + " 真实根因 mmproj_missing password=private-value"
    with logger.contextualize(run_id="full-run-id"):
        with pytest.raises(RuntimeError):
            async with emitter.observe(phase="model", name="model", call_id="physical-call"):
                raise RuntimeError(reason)
    file_text, terminal = path.read_text(), capsys.readouterr().err
    for output in (file_text, terminal):
        assert "真实根因 mmproj_missing" in output and "private-value" not in output
        assert "test_logger.py" in output
        assert "Traceback (most recent call last)" in output
    assert "[full-run][worker][physical]" in terminal
    assert "run_id=full-run-id" in file_text and "call_id=physical-call" in file_text
    assert "full-conversation-id" in file_text
    assert frames[-1]["state"] == "failed"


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

    from app.services import runs as module

    from tests.conftest import make_test_client
    from tests.test_chat_api_sse import ScriptAgent, login

    path = setup_logger(tmp_path / "logs", settings.logging, enqueue=False)
    original = module.build_user_message

    async def prepare(*args: Any, **kwargs: Any) -> Any:
        """在真实上下文准备调用中发出跨线程日志。"""
        await asyncio.to_thread(logger.info, "附件阶段线程探针")
        return await original(*args, **kwargs)

    monkeypatch.setattr(module, "build_user_message", prepare)
    async with make_test_client(agent=ScriptAgent(), workspace_root=tmp_path / "work", memory_root=tmp_path / "memory") as client:
        headers = await login(client)
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        response = await client.post(f"/api/v1/conversations/{conv}/runs", headers=headers, json={'action': 'send', 'content': [{'type': 'text', 'text': "测试日志"}]})
        run_id = response.json()["data"]["id"]
        await client.get(f"/api/v1/runs/{run_id}/events", headers=headers)
    line = next(line for line in path.read_text().splitlines() if "附件阶段线程探针" in line)
    assert conv in line and f"run_id={run_id}" in line
    assert response.headers["X-Request-ID"] in line


def test_converted_tool_failure_keeps_original_exception(tmp_path: Path) -> None:
    """被官方工具错误边界转换的异常仍有完整原因、堆栈和工具调用标识。"""
    from langchain.agents.middleware.types import ToolCallRequest
    from langchain_core.tools import ToolException

    from app.agent.runtime.errors import format_tool_error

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


async def test_vision_usage_shares_call_id_with_lifecycle(
    review: BaseTool,
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """视觉生命周期与 Usage 刷新通知使用同一物理调用编号，并关联父工具。"""
    from dataclasses import replace
    from unittest.mock import Mock
    from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
    from langchain_core.messages import AIMessage
    from app.core.logger import CURRENT_CALL_ID

    path = setup_logger(
        tmp_path, LoggingSettings(level="DEBUG", rotation="00:00", retention="7 days"), enqueue=False,
    )
    monkeypatch.setattr("app.agent.tools.vision.settings", settings)
    model = FakeMessagesListChatModel(
        responses=[AIMessage(content="private vision result", usage_metadata={"input_tokens": 4, "output_tokens": 2, "total_tokens": 6})],
    )
    monkeypatch.setattr("app.agent.tools.vision.get_vision_client", Mock(
        return_value=(model, asyncio.Semaphore(3)),
    ))
    token = CURRENT_CALL_ID.set("parent-tool")
    try:
        await review.ainvoke({"image_url": "https://example.test/image.png", "prompt": "private prompt"})
    finally:
        CURRENT_CALL_ID.reset(token)
    await logger.complete()
    lines = [line for line in path.read_text().splitlines() if "agent=vision" in line]
    assert any("触发 Run Usage 刷新" in line for line in lines)
    call_ids = {line.split("call_id=")[1].split(" · ")[0] for line in lines}
    assert len(call_ids) == 1
    assert all("parent_call_id=parent-tool" in line for line in lines)
    assert "private" not in path.read_text()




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
