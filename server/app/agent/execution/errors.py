"""将工具异常转换为可恢复回执，将运行终止原因转换为结构化错误码与中文提示。"""

import asyncio

import httpx
import openai
from langchain.agents.middleware.model_call_limit import ModelCallLimitExceededError
from langchain.agents.middleware.types import ToolCallRequest
from langchain_core.exceptions import (
    ContextOverflowError,
    ModelAPIError,
    ModelConnectionError,
    ModelRateLimitError,
    ModelTimeoutError,
)
from langchain_core.tools import ToolException
from langgraph.errors import GraphRecursionError
from pydantic import ValidationError

from app.agent.llm import ModelError
from app.core.logger import error_reason, iter_exception_chain, log_exception


class OutputTruncatedError(RuntimeError):
    """模型响应因达到输出 Token 上限而提前截断。"""


class ContextCapacityError(RuntimeError):
    """输入估算或上一轮响应已超出所选模型的上下文容量。"""


_CONTEXT_CAPACITY_MESSAGE = "当前对话内容已超出所选模型的上下文容量，请新建对话、移除部分附件或切换更大上下文模型"


def model_error_code(exc: BaseException) -> str:
    """从标准 OpenAI 错误响应体中提取稳定错误码，供上下文压缩与错误分类共用。"""
    for err in iter_exception_chain(exc):
        body = getattr(err, "body", None)
        if isinstance(body, dict):
            error = body.get("error")
            if isinstance(error, dict):
                code = error.get("code")
                if isinstance(code, str) and code:
                    return code
        code = getattr(err, "code", None)
        if isinstance(code, str) and code:
            return code
    return ""


def is_context_length_exceeded(exc: BaseException) -> bool:
    """判断异常是否携带标准 context_length_exceeded 错误码。"""
    return model_error_code(exc) == "context_length_exceeded"


def classify_run_error(exc: BaseException) -> tuple[str, str, bool]:
    """按异常类型归类运行失败，返回 (错误码, 可读中文提示, 是否为预期外部/业务故障)。"""
    for err in iter_exception_chain(exc):
        if isinstance(err, OutputTruncatedError):
            return (
                "output_truncated",
                "模型输出达到上限，本轮未完成；请缩小单次任务或分段继续",
                True,
            )
        if isinstance(err, ContextCapacityError):
            return (
                "context_overflow",
                str(err).strip() or _CONTEXT_CAPACITY_MESSAGE,
                True,
            )
        if isinstance(err, ModelCallLimitExceededError):
            return (
                "call_limit",
                f"已达到本轮 {err.run_limit} 次模型调用上限，已有文件已保留在工作区，可发送新指令继续完成剩余任务",
                True,
            )
        if isinstance(err, GraphRecursionError):
            return (
                "recursion_limit",
                "已达到本轮执行步骤上限，已有文件已保留在工作区，可点击继续执行",
                True,
            )
        if isinstance(err, asyncio.CancelledError):
            return ("cancelled", "任务已停止", True)
        if isinstance(err, ContextOverflowError) or is_context_length_exceeded(err):
            return (
                "context_overflow",
                "当前对话内容超出模型上下文上限，请精简提问或新建会话后重试",
                True,
            )
        status_code = getattr(err, "status_code", None)
        if isinstance(err, (ModelRateLimitError, openai.RateLimitError)) or status_code == 429:
            return (
                "rate_limit",
                "模型当前请求过多，正在限流，请稍等片刻后继续或切换其他模型",
                True,
            )
        if (
            isinstance(err, (ModelTimeoutError, openai.APITimeoutError, TimeoutError))
            or model_error_code(err) == "timeout"
            or status_code in {408, 504}
        ):
            return (
                "timeout",
                "模型响应超时，可点击继续执行保留已有进度，或重新生成",
                True,
            )
        if (
            isinstance(err, (openai.AuthenticationError, openai.PermissionDeniedError))
            or status_code in {401, 403}
        ):
            return (
                "auth_error",
                "模型服务鉴权失败，请联系管理员检查模型配置",
                True,
            )
        if isinstance(err, ModelError):
            return ("model_error", str(err).strip() or "模型服务暂时不可用，请稍后重试", True)
        if (
            isinstance(
                err,
                (
                    ModelConnectionError,
                    openai.APIConnectionError,
                    ModelAPIError,
                    openai.InternalServerError,
                    httpx.HTTPError,
                ),
            )
            or (isinstance(status_code, int) and status_code >= 500)
        ):
            return (
                "upstream_unavailable",
                "模型服务暂时不可用，请稍后重试或切换其他模型",
                True,
            )
    return ("internal_error", "回答生成过程中遇到异常，请稍后重试", False)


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
    if not (
        isinstance(exc, (
            ValidationError, ToolException, FileNotFoundError, PermissionError,
            IsADirectoryError, NotADirectoryError, UnicodeError,
        ))
        or (
            name in {"ls", "read_file", "write_file", "edit_file", "delete", "glob", "grep"}
            and isinstance(exc, ValueError)
        )
    ):
        # 未列入白名单的异常继续向上传播，避免把编程错误或基础设施故障伪装成工具回执。
        return None
    # 参数、路径与业务校验类错误可安全回传给模型，由模型自行修正后重试。
    result = f"工具 {name} 执行失败：{str(exc)[:400]}。请检查参数或换用其他方式后继续。"
    log_exception(
        exc, "工具异常已转换为错误回执；原因：{}；影响：交由 Agent 决定后续操作",
        error_reason(exc), level="WARNING", tool=name, call_id=request.tool_call["id"],
    )
    return result
