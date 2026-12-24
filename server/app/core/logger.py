"""基于 Loguru 的全局日志初始化与 Uvicorn/第三方标准库日志接管。"""

from __future__ import annotations

import inspect
import logging
import re
import subprocess
import sys
import traceback
from collections.abc import Iterator
from functools import partial
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from loguru import logger

if TYPE_CHECKING:
    from app.core.config import LoggingSettings

CONSOLE_FORMAT = (
    "<green>{time:HH:mm:ss}</green> "
    "<level>{extra[level_label]}</level> {extra[console_context]}"
    "<level>{message}</level>"
)

FILE_FORMAT = (
    "{time:YYYY-MM-DD HH:mm:ss.SSS} | {level:<8} | "
    "{name}:{function}:{line} - {message}{extra[trace_context]}"
)

_UVICORN_LOGGERS: tuple[str, ...] = ("uvicorn", "uvicorn.error", "uvicorn.access", "fastapi")
_NOISY_LOGGERS: tuple[str, ...] = ("httpx", "httpx2", "httpcore", "httpcore2", "urllib3", "openai")
CURRENT_CALL_ID: ContextVar[str | None] = ContextVar("log_call_id", default=None)


def redact_log(text: str) -> str:
    """隐藏日志中的凭据和内联图片，保留错误原因、地址与调用位置。"""
    def mask(match: re.Match[str]) -> str:
        """保留 JSON 字段值引号，普通文本凭据统一替换为稳定占位符。"""
        quoted_key = re.search(r"[\"']\s*:\s*$", match[1]) is not None
        quote = match[2][0] if quoted_key and match[2][0] in {"\"", "'"} else ""
        return match[1] + quote + "[redacted]" + quote

    text = re.sub(r"(data:[^\s;,]+;base64,)[A-Za-z0-9+/=]+", r"\1[omitted]", text)
    text = re.sub(r"(?i)([\"']base64[\"']\s*:\s*)[\"'][^\"']*[\"']", r"\1[omitted]", text)
    text = re.sub(r"\b(?:nvapi-[A-Za-z0-9_-]{16,}|sk-[A-Za-z0-9_-]{16,}|ak-[A-Za-z0-9_-]{16,})\b", "[redacted]", text)
    text = re.sub(r"(?i)((?:bearer|basic)\s+)[\w.+/=\-]+", r"\1[redacted]", text)
    text = re.sub(r"(\w[\w+.-]*://)[^/@\s]+@", r"\1[redacted]@", text)
    text = re.sub(r"(https?://[^\s?\"'<>]+)\?[^\s\"'<>]*", r"\1?[redacted]", text)
    text = re.sub(
        r"(?i)(--(?:api[-_]key|password|passwd|access[-_]token|token|secret)(?:=|\s+))"
        r"(\[redacted\]|\"[^\"\n]*\"|'[^'\n]*'|[^\s]+)", mask, text,
    )
    return re.sub(
        r"(?i)(\b(?:api[ _-]?key(?: provided)?|password|passwd|access_token|refresh_token|token|secret)\b"
        r"[\"']?\s*[:=]\s*)(\[redacted\]|\"[^\"\n]*\"|'[^'\n]*'|[^\s,;&}\])]+)",
        mask,
        text,
    )


def _extract_request_url(exc: BaseException) -> str | None:
    """从异常携带的响应或请求对象中安全提取目标 URL。"""
    response = getattr(exc, "response", None)
    url = getattr(response, "url", None) if response is not None else None
    if url is None:
        # 连接或超时异常尚未收到响应对象，但 request 上可能保留目标地址；
        # httpx2.RequestError 在未绑定请求时访问 .request 属性会抛 RuntimeError。
        try:
            request = getattr(exc, "request", None)
        except RuntimeError:
            request = None
        url = getattr(request, "url", None) if request is not None else None
    return str(url) if url is not None else None


def _next_exception_cause(exc: BaseException) -> BaseException | None:
    """提取下一层显式/隐式异常原因，兼容 httpcore2 保存在 args[0] 的根因。"""
    cause = exc.__cause__
    if cause is None and not exc.__suppress_context__:
        cause = exc.__context__
    # httpcore2 连接池在重抛时会执行 `raise exc from None` 清除 __cause__，
    # 原始底层异常（如 EndOfStream / BrokenResourceError / SSLError）仍保存在 args[0]。
    if cause is None and len(exc.args) == 1 and isinstance(exc.args[0], BaseException):
        cause = exc.args[0]
    return cause


def iter_exception_chain(exc: BaseException) -> Iterator[BaseException]:
    """深度优先遍历异常链与并行异常组，统一处理 __cause__、__context__ 与 httpcore2 args[0]。"""
    pending = [exc]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, BaseExceptionGroup):
            pending.extend(reversed(current.exceptions))
            continue
        yield current
        cause = _next_exception_cause(current)
        if cause is not None:
            pending.append(cause)


def extract_error_meta(exc: BaseException) -> dict[str, Any]:
    """遍历异常链提取首个有效的结构化诊断字段（异常类型、状态码、请求 ID、URL、call_id）。"""
    meta: dict[str, Any] = {}
    for current in iter_exception_chain(exc):
        meta.setdefault("error_type", type(current).__name__)
        status_code = getattr(current, "status_code", None)
        if status_code is not None:
            meta.setdefault("status_code", status_code)
        provider_req_id = getattr(current, "request_id", None)
        if provider_req_id is not None:
            meta.setdefault("provider_request_id", str(provider_req_id))
        url = _extract_request_url(current)
        if url is not None:
            meta.setdefault("url", url)
        call_id = getattr(current, "call_id", None)
        if call_id:
            meta.setdefault("call_id", str(call_id))
    return meta


def error_reason(exc: BaseException) -> str:
    """提取异常及其底层原因，展开并行异常并去重重复包裹的异常信息。"""
    reasons: list[str] = []
    seen_fingerprints: list[tuple[str, frozenset[str]]] = []
    for current in iter_exception_chain(exc):
        core_message = str(current).strip()
        message = core_message or "底层未提供详细消息"
        if isinstance(current, (subprocess.CalledProcessError, subprocess.TimeoutExpired)) and current.stderr:
            stderr = current.stderr
            message += "\n转换器 stderr：" + (stderr.decode("utf-8", errors="replace") if isinstance(stderr, bytes) else stderr)
        notes = getattr(current, "__notes__", ())
        if notes:
            cleaned_notes = [note.replace("\n", " · ").strip() for note in notes if str(note).strip()]
            if cleaned_notes:
                message += " · " + " · ".join(cleaned_notes)
        fields: list[str] = []
        for key in ("status_code", "request_id"):
            value = getattr(current, key, None)
            if value is not None:
                label = "provider_request_id" if key == "request_id" else key
                fields.append(f"{label}={value}")
        url = _extract_request_url(current)
        if url is not None:
            fields.append(f"url={url}")
        field_set = frozenset(fields)
        # 当外层封装异常与底层原因拥有完全一致的非空消息且元数据为子集时，跳过重复输出。
        is_duplicate = bool(core_message) and not notes and any(
            prev_msg == core_message and field_set <= prev_fields
            for prev_msg, prev_fields in seen_fingerprints
        )
        if not is_duplicate:
            if fields:
                message += " [" + " · ".join(fields) + "]"
            reasons.append(f"{type(current).__name__}: {message}")
            seen_fingerprints.append((core_message, field_set))
    return "；底层原因：".join(reasons)


def logged_error_id(exc: BaseException) -> str:
    """查找当前异常及显式原因已记录的故障编号，用于传播时关联原始堆栈。"""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if error_id := getattr(current, "_app_error_id", ""):
            return error_id
        current = current.__cause__ or (None if current.__suppress_context__ else current.__context__)
    return ""


def log_exception(
    exc: BaseException,
    message: str,
    *args: Any,
    level: str = "ERROR",
    include_traceback: bool = True,
    **fields: Any,
) -> str:
    """在故障首次出现时记录异常链与结构化诊断字段，传播边界仅关联同一故障编号。"""
    previous = logged_error_id(exc)
    error_id = previous or uuid4().hex
    meta = extract_error_meta(exc)
    for key in ("error_type", "status_code", "provider_request_id", "call_id"):
        if key not in fields and meta.get(key) is not None:
            fields[key] = meta[key]
    exception = None if (previous or not include_traceback) else exc
    logger.bind(error_id=error_id, **fields).opt(depth=1, exception=exception).log(
        level, message, *args,
    )
    return error_id


def _format_trace(record: dict[str, Any]) -> None:
    """分别组织终端短标识和文件完整关联字段，并脱敏消息与异常链。"""
    extra = record["extra"]
    if not extra.get("call_id"):
        extra["call_id"] = CURRENT_CALL_ID.get()
    labels = []
    identity = extra.get("run_id") or extra.get("request_id")
    if identity:
        labels.append(str(identity)[:8])
    if extra.get("agent"):
        labels.append(str(extra["agent"]))
    if extra.get("call_id"):
        labels.append(str(extra["call_id"]).removeprefix("call_")[:8])
    extra["console_context"] = redact_log("".join(f"[{label}]" for label in labels) + (" " if labels else ""))
    extra["level_label"] = "WARN" if record["level"].name == "WARNING" else record["level"].name
    fields = []
    for key in (
        "request_id", "user_id", "conversation_id", "run_id", "agent", "phase", "tool",
        "model", "category", "error_type", "status_code", "provider_request_id",
        "call_id", "parent_call_id", "execution_id", "error_id", "mcp_server",
    ):
        if extra.get(key) is not None and extra.get(key) != "":
            fields.append(f"{key}={extra[key]}")
    if extra.get("http_method"):
        fields.append(f"http={extra['http_method']} {extra['http_path']}")
    extra["trace_context"] = redact_log(" · " + " · ".join(fields)) if fields else ""
    record["message"] = redact_log(record["message"])
    exception = record["exception"]
    if exception and extra.get("error_id"):
        # 只标记真正进入日志出口的异常；被日志级别过滤的尝试不能隐藏后续堆栈。
        exception.value._app_error_id = extra["error_id"]
    # 标准库堆栈保留源文件和异常链，不展开请求、对话等局部变量。
    extra["exception_text"] = redact_log("".join(traceback.format_exception(*exception))) if exception else ""


def _log_format(record: dict[str, Any], *, console: bool) -> str:
    """按日志来源选择版式，终端与文件均追加完整异常堆栈。"""
    template = CONSOLE_FORMAT if console else FILE_FORMAT
    return template + "\n{extra[exception_text]}"


class _InterceptHandler(logging.Handler):
    """将 Uvicorn 及第三方依赖发出的标准库日志统一转发给 Loguru。"""

    def emit(self, record: logging.LogRecord) -> None:
        """映射日志级别与真实调用栈深度后写入 Loguru。"""
        if record.name == "uvicorn.access":
            return
        if record.exc_info and record.exc_info[1] is not None:
            if record.name == "uvicorn.error" and logged_error_id(record.exc_info[1]):
                return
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


def setup_console_logger(level: str = "INFO") -> None:
    """在配置和业务模块加载前启用脱敏终端日志，并接管标准库日志。"""
    logger.configure(patcher=_format_trace)
    logger.remove()
    logger.add(
        sys.stderr, level=level, format=partial(_log_format, console=True),
        colorize=sys.stderr.isatty(), diagnose=False,
    )
    logging.basicConfig(handlers=[_InterceptHandler()], level=0, force=True)
    for name in _UVICORN_LOGGERS:
        lib_logger = logging.getLogger(name)
        lib_logger.handlers.clear()
        lib_logger.setLevel(logging.NOTSET)
        lib_logger.disabled = False
        lib_logger.propagate = True
    for name in _NOISY_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)


def setup_logger(
    logs_dir: Path,
    cfg: LoggingSettings,
    *,
    enqueue: bool = True,
) -> Path:
    """初始化终端与轮转文件日志。"""
    target_dir = logs_dir.resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    log_file = target_dir / "app.log"
    level = cfg.level.upper()
    setup_console_logger(level)
    logger.add(
        log_file,
        level=level,
        format=partial(_log_format, console=False),
        rotation=cfg.rotation,
        retention=cfg.retention,
        encoding="utf-8",
        enqueue=enqueue,
        diagnose=False,
    )
    return log_file
