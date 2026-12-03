"""基于 Loguru 的全局日志初始化与 Uvicorn/第三方标准库日志接管。"""

from __future__ import annotations

import inspect
import logging
import sys
import traceback
from functools import partial
from pathlib import Path
from typing import Any

from loguru import logger

from app.config import LoggingSettings, settings

CONSOLE_FORMAT = (
    "<green>{time:YYYY-MM-DD HH:mm:ss.SSS}</green> | "
    "<level>{level:<8}</level> | "
    "<cyan>{name}</cyan>:<cyan>{function}</cyan>:<cyan>{line}</cyan> - "
    "<level>{message}</level>"
)

FILE_FORMAT = "{time:YYYY-MM-DD HH:mm:ss.SSS} | {level:<8} | {name}:{function}:{line} - {message}"

_UVICORN_LOGGERS: tuple[str, ...] = ("uvicorn", "uvicorn.error", "uvicorn.access", "fastapi")
_NOISY_LOGGERS: tuple[str, ...] = ("httpx", "httpcore", "urllib3", "openai")


def error_reason(exc: BaseException) -> str:
    """提取异常及其底层原因，展开并行异常，不用空消息掩盖故障。"""
    reasons: list[str] = []
    pending = [exc]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, BaseExceptionGroup):
            pending.extend(reversed(current.exceptions))
        else:
            message = str(current).strip() or "底层未提供详细消息"
            notes = getattr(current, "__notes__", ())
            if notes:
                message += "\n" + "\n".join(notes)
            reasons.append(f"{type(current).__name__}: {message}")
        cause = current.__cause__
        if cause is None and not current.__suppress_context__:
            cause = current.__context__
        if cause is not None:
            pending.append(cause)
    return "；底层原因：".join(reasons)


def _format_trace(record: dict[str, Any]) -> None:
    """为 Agent 日志组装单行事件，补齐会话身份并保留完整异常链。"""
    extra = record["extra"]
    if extra.get("agent_trace"):
        agent = str(extra.get("agent_name") or "-").removesuffix("_summary")
        label = extra.get("call_label") or ""
        head = f"[{agent}]" + (f" [{label}]" if label else "")
        body = str(record["message"]).strip()
        line = f"{head} {extra.get('action', '')}" + (f" · {body}" if body else "")
        user_id = str(extra.get("user_id") or "")
        conversation_id = str(extra.get("conversation_id") or "")
        if user_id or conversation_id:
            line += f" · u={user_id[:8] or '-'} · c={conversation_id[:8] or '-'}"
        record["message"] = line.rstrip()
    elif extra.get("user_id") or extra.get("conversation_id"):
        record["message"] = (
            f"[userid={extra.get('user_id', '-')}] "
            f"[conversationid={extra.get('conversation_id', '-')}] " + record["message"]
        )
    exception = record["exception"]
    # 标准库格式保留完整异常链且不展开局部变量；仅写入文件。
    extra["exception_text"] = "".join(traceback.format_exception(*exception)) if exception else ""


def _log_format(record: dict[str, Any], *, console: bool) -> str:
    """按日志来源选择版式，终端只显示原因，文件追加完整堆栈。"""
    template = CONSOLE_FORMAT if console else FILE_FORMAT
    if record["extra"].get("agent_trace"):
        template = (
            "<green>{time:YYYY-MM-DD HH:mm:ss.SSS}</green>  <level>{level:<7}</level>  {message}"
            if console
            else "{time:YYYY-MM-DD HH:mm:ss.SSS}  {level:<7}  {message}"
        )
    return template + ("\n" if console else "\n{extra[exception_text]}")


class _InterceptHandler(logging.Handler):
    """将 Uvicorn 及第三方依赖发出的标准库日志统一转发给 Loguru。"""

    def emit(self, record: logging.LogRecord) -> None:
        """映射日志级别与真实调用栈深度后写入 Loguru。"""
        try:
            level: str | int = logger.level(record.levelname).name
        except ValueError:
            level = record.levelno

        frame, depth = inspect.currentframe(), 0
        while frame is not None:
            filename = frame.f_code.co_filename
            is_logging = filename == logging.__file__
            is_frozen = "importlib" in filename and "_bootstrap" in filename
            if depth > 0 and not (is_logging or is_frozen):
                break
            frame = frame.f_back
            depth += 1

        message = record.getMessage()
        if record.exc_info and record.exc_info[1] is not None:
            message += "\n    原因：" + error_reason(record.exc_info[1])
        logger.opt(depth=depth, exception=record.exc_info).log(level, message)


def setup_logger(
    logs_dir: Path | None = None,
    cfg: LoggingSettings | None = None,
    *,
    enqueue: bool = True,
) -> Path:
    """初始化全局 Loguru 终端与按日轮转文件输出，并接管 Uvicorn/第三方标准库日志。

    Args:
        logs_dir: 日志落盘目录，未指定时使用 `settings.logs_dir`。
        cfg: 可选日志级别与轮转配置，未指定时使用 `settings.logging`。
        enqueue: 文件写入是否启用异步安全队列（测试场景可关闭便于即时断言）。

    Returns:
        初始化完成的日志文件路径（`<logs_dir>/app.log`）。
    """
    log_cfg = cfg or settings.logging
    target_dir = (logs_dir or settings.logs_dir).resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    log_file = target_dir / "app.log"
    level = log_cfg.level.upper()

    logger.configure(patcher=_format_trace)
    logger.remove()
    logger.add(
        sys.stderr,
        level=level,
        format=partial(_log_format, console=True),
        colorize=True,
        backtrace=True,
        diagnose=False,
    )
    logger.add(
        log_file,
        level=level,
        format=partial(_log_format, console=False),
        rotation=log_cfg.rotation,
        retention=log_cfg.retention,
        encoding="utf-8",
        enqueue=enqueue,
        backtrace=True,
        diagnose=False,
    )

    intercept = _InterceptHandler()
    logging.basicConfig(handlers=[intercept], level=0, force=True)
    for name in _UVICORN_LOGGERS:
        lib_logger = logging.getLogger(name)
        lib_logger.handlers.clear()
        lib_logger.setLevel(logging.NOTSET)
        lib_logger.disabled = False
        lib_logger.propagate = True
    for name in _NOISY_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
    return log_file
