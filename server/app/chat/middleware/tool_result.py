"""转换明确可恢复的工具错误，交由官方 ToolErrorMiddleware 统一处理。"""

from __future__ import annotations

from langchain.agents.middleware import ToolErrorMiddleware
from langchain.agents.middleware.types import ToolCallRequest
from langchain_core.exceptions import (
    ModelAPIError,
    ModelConnectionError,
    ModelRateLimitError,
    ModelTimeoutError,
)
from langchain_core.tools import ToolException
from mcp import MCPError
from pydantic import ValidationError

from app.chat.model import (
    ModelOutputTruncatedError,
    ModelProtocolError,
)
from app.chat.workspace import UnsafePathError
from app.logger import error_reason, log_exception

# 子任务内部可恢复的模型异常：单个 Worker 失败不能作废其他并发任务的成果。
# 鉴权、权限、模型不存在与上下文溢出不在其中，这些错误需要用户处理而不是重试。
_SUBTASK_ERRORS = (
    ModelAPIError,
    ModelConnectionError,
    ModelRateLimitError,
    ModelTimeoutError,
    ModelOutputTruncatedError,
    ModelProtocolError,
)

def format_tool_error(
    exc: Exception,
    request: ToolCallRequest,
) -> str | None:
    """只转换参数、路径及明确可恢复的业务错误。

    Args:
        exc: 工具执行抛出的异常。
        request: 当前工具请求，用于定位工具名称。

    Returns:
        保留原始原因的错误文案，或 None 表示继续传播原异常。
    """
    name = request.tool_call["name"]
    if name == "task" and isinstance(exc, _SUBTASK_ERRORS):
        # 子智能体异常在 task 边界转换成可恢复结果，保留其他并发 Worker 的成果。
        result = (
            f"子任务执行失败：{type(exc).__name__}: {str(exc)[:300]}。"
            "已经生成的文件保留，请检查工作区进度后决定是否继续、重新委派或自行完成。"
        )
    elif isinstance(exc, MCPError):
        result = f"MCP 工具 {name} 执行失败：{str(exc).splitlines()[0][:400]}。检查参数与节点引用后修正调用。"
    elif name in {"write_file", "append_file"} and isinstance(exc, OSError):
        result = (
            f"Write failed: {type(exc).__name__} (errno={exc.errno}): {str(exc)[:400]}. "
            "The write result may be uncertain. Read the file tail before retrying; never blindly append again."
        )
    elif not isinstance(
        exc,
        (
            ValidationError,
            ToolException,
            FileNotFoundError,
            PermissionError,
            IsADirectoryError,
            NotADirectoryError,
            UnsafePathError,
            UnicodeError,
        ),
    ):
        return None
    else:
        result = f"工具 {name} 执行失败：{str(exc)[:400]}。请检查参数或换用其他方式后继续。"
    log_exception(
        exc, "工具异常已转换为错误回执；原因：{}；影响：交由 Agent 决定后续操作",
        error_reason(exc), level="WARNING", tool=name, call_id=request.tool_call["id"],
    )
    return result


def build_tool_error_middleware() -> ToolErrorMiddleware:
    """构建统一捕获可恢复工具异常的官方错误边界中间件。"""
    return ToolErrorMiddleware(on_error=format_tool_error)
