"""将工具异常转换为可恢复回执，将运行终止原因转换为用户提示。"""

import asyncio

from langchain.agents.middleware.model_call_limit import ModelCallLimitExceededError
from langchain.agents.middleware.types import ToolCallRequest
from langchain_core.exceptions import (
    ContextOverflowError, ModelAPIError, ModelConnectionError, ModelRateLimitError, ModelTimeoutError,
)
from langchain_core.tools import ToolException
from langgraph.errors import GraphRecursionError
from mcp import MCPError
from pydantic import ValidationError

from app.agent.harness.context.messages import ContextDataError
from app.agent.runtime.model import ModelOutputTruncatedError, ModelProtocolError
from app.core.logger import error_reason, log_exception, redact_log

# 子任务内部可恢复的模型异常：单个 Worker 失败不能作废其他并发任务的成果。
# 鉴权、权限、模型不存在与上下文溢出不在其中，这些错误需要用户处理而不是重试。
_SUBTASK_ERRORS = (
    ModelCallLimitExceededError,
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
    elif not (
        isinstance(exc, (
            ValidationError, ToolException, FileNotFoundError, PermissionError,
            IsADirectoryError, NotADirectoryError, UnicodeError,
        ))
        or (
            name in {"ls", "read_file", "write_file", "edit_file", "delete", "glob", "grep"}
            and isinstance(exc, ValueError)
        )
    ):
        return None
    else:
        result = f"工具 {name} 执行失败：{str(exc)[:400]}。请检查参数或换用其他方式后继续。"
    log_exception(
        exc, "工具异常已转换为错误回执；原因：{}；影响：交由 Agent 决定后续操作",
        error_reason(exc), level="WARNING", tool=name, call_id=request.tool_call["id"],
    )
    return result


def format_run_error(exc: BaseException) -> tuple[str, bool]:
    """将底层异常转换为保留真实原因且已脱敏的用户提示及重试建议。"""
    if isinstance(exc, ContextDataError):
        return str(exc), False
    if isinstance(exc, ModelCallLimitExceededError):
        return (
            f"已达到本轮 {exc.run_limit} 次模型调用上限，已有文件保留在工作区，可发送新指令继续未完成的任务",
            False,
        )
    if isinstance(exc, GraphRecursionError):
        return "已达到本轮图执行步骤保护上限，已有文件保留在工作区", False
    if isinstance(exc, asyncio.CancelledError):
        return "生成已取消", False
    detail = redact_log(error_reason(exc))
    if len(detail) > 1200:
        detail = detail[:1200] + "…"
    if isinstance(exc, ModelTimeoutError):
        return f"模型请求超时：{detail}", True
    if isinstance(exc, asyncio.TimeoutError):
        return f"操作等待超时：{detail}", True
    if isinstance(exc, ContextOverflowError):
        return f"当前输入超过模型上下文预算：{detail}", False
    if isinstance(exc, ModelOutputTruncatedError):
        return f"模型输出达到上限被截断：{detail}", True
    if isinstance(exc, ModelProtocolError):
        return f"模型返回的工具调用协议不完整：{detail}", True
    if isinstance(exc, ModelRateLimitError):
        return f"模型请求触发限流：{detail}", True
    if isinstance(exc, ModelConnectionError):
        return f"模型连接失败：{detail}", True
    if isinstance(exc, ModelAPIError):
        return f"模型接口报错：{detail}", True
    return f"生成失败：{detail}", False
