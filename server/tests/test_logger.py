"""Loguru 全局日志初始化、标准库接管与未捕获异常落盘测试。"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from loguru import logger

from app.config import LoggingSettings
from app.logger import error_reason, setup_logger
from app.main import create_app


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
    assert text.count("GET /healthz 200") == 1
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

    application = create_app(
        agent=_DisabledAgent(),  # type: ignore[arg-type]
        workspace_root=tmp_path / "chat",
        memory_root=tmp_path / "memory",
        init_database=False,
    )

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
    assert "未捕获异常 GET /boom-test" in text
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


def test_agent_layout_and_file_only_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """终端仅输出明确原因，文件保留完整异常链且不打印局部变量，原始原因不脱敏。"""
    from app.chat.middleware.trace import _TraceEmitter
    from app.chat.schemas import RunResult
    from app.chat.workspace import ChatPrincipal

    path = setup_logger(
        tmp_path, LoggingSettings(level="INFO", rotation="00:00", retention="7 days"), enqueue=False
    )
    emitter = _TraceEmitter(
        "tutor",
        result=RunResult(),
        principal=ChatPrincipal("user-1", "conv-1", tmp_path, tmp_path),
    )
    with logger.contextualize(user_id="user-1", conversation_id="conv-1"):
        emitter.log(
            "开始",
            '参数：command=echo {"中文": 1}',
            phase="tool",
            name="execute",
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
        assert (
            '[tutor] [execute] 开始 · 参数：command=echo {"中文": 1} · u=user-1 · c=conv-1'
            in text
        )
        assert 'echo {"中文": 1}' in text
        assert "连接被拒绝" in text and "password=private" in text
        assert "trace:log:" not in text
    assert "Traceback (most recent call last)" not in terminal
    assert "Traceback (most recent call last)" in file_text
    assert "direct cause" in file_text
    assert "\x1b[" not in file_text


@pytest.mark.asyncio
async def test_concurrent_trace_logs_keep_session_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """交错执行的会话日志身份独立，内部调用 ID 不进入展示标题。"""
    import asyncio

    from langchain.agents.middleware.types import ToolCallRequest
    from langchain_core.messages import ToolMessage

    from app.chat.middleware import trace as module
    from app.chat.schemas import RunResult
    from app.chat.workspace import ChatPrincipal

    path = setup_logger(
        tmp_path, LoggingSettings(level="INFO", rotation="00:00", retention="7 days"), enqueue=False
    )
    frames: list[dict[str, Any]] = []
    records: list[dict[str, Any]] = []
    monkeypatch.setattr(module, "get_stream_writer", lambda: frames.append)
    monkeypatch.setattr(module, "get_config", lambda: {"metadata": {}})

    def capture(message: Any) -> None:
        """捕获经过全局格式化的完整单条记录，核对并发会话内容。"""
        records.append(message.record)

    async def run(user: str, conv: str) -> None:
        """交错进入独立调用作用域。"""
        trace = module.ToolTraceMiddleware(
            "worker",
            result=RunResult(),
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
    assert text.count("u=u1 · c=c1") == 2
    assert text.count("u=u2 · c=c2") == 2
    assert "u=u1 · c=c2" not in text
    assert "call=call_c1 parent=-" in text and "call=call_c2 parent=-" in text
    assert "password=private" in text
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
        assert "[execute]" in terminal
        assert "参数：" in start_record
        assert "结果：" in terminal
        assert start["args"]["command"] in start_record
        assert end["result"] in terminal and module.duration(end["elapsed_ms"]) in terminal
        assert ("c2" if conv == "c1" else "c1") not in terminal
