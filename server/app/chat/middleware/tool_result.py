"""转换明确可恢复的工具错误，校正执行状态并保留原始返回内容。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any

from langchain.agents.middleware import ToolErrorMiddleware
from langchain.agents.middleware.types import ToolCallRequest
from langchain_core.exceptions import (
    ModelAPIError,
    ModelConnectionError,
    ModelRateLimitError,
    ModelTimeoutError,
)
from langchain_core.messages import BaseMessage, ToolMessage, convert_to_messages
from langchain_core.tools import ToolException
from langchain_openai import StreamChunkTimeoutError
from langgraph.types import Command
from mcp import MCPError
from pydantic import ValidationError

from app.chat.model import (
    ModelOutputTruncatedError,
    ModelProtocolError,
)
from app.chat.workspace import UnsafePathError

# 子任务内部可恢复的模型异常：单个 Worker 失败不能作废其他并发任务的成果。
# 鉴权、权限、模型不存在与上下文溢出不在其中，这些错误需要用户处理而不是重试。
_SUBTASK_ERRORS = (
    ModelAPIError,
    ModelConnectionError,
    ModelRateLimitError,
    ModelTimeoutError,
    StreamChunkTimeoutError,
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
        return (
            f"子任务执行失败：{type(exc).__name__}: {str(exc)[:300]}。"
            "已经生成的文件保留，请检查工作区进度后决定是否继续、重新委派或自行完成。"
        )
    if isinstance(exc, MCPError):
        return f"MCP 工具 {name} 执行失败：{str(exc).splitlines()[0][:400]}。检查参数与节点引用后修正调用。"
    if name in {"write_file", "append_file"} and isinstance(exc, OSError):
        return (
            f"Write failed: {type(exc).__name__} (errno={exc.errno}): {str(exc)[:400]}. "
            "The write result may be uncertain. Read the file tail before retrying; never blindly append again."
        )
    if not isinstance(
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
    detail = str(exc)[:400]
    return f"工具 {name} 执行失败：{detail}。请检查参数或换用其他方式后继续。"


def normalize_tool_result(message: ToolMessage) -> ToolMessage:
    """校正 Shell 非零退出的失败状态，不修改工具正文或元数据。"""
    if (
        message.name == "execute"
        and isinstance(message.artifact, dict)
        and message.artifact.get("exit_code") not in (None, 0)
        and message.status != "error"
    ):
        return message.model_copy(update={"status": "error"})
    return message


def normalize_messages(value: Any) -> Any:
    """归一化 Command 的消息字段，只校正其中的工具状态，不遍历其他状态。"""
    single = isinstance(value, (BaseMessage, dict))
    messages = convert_to_messages([value] if single else value)
    cleaned = [
        normalize_tool_result(message) if isinstance(message, ToolMessage) else message
        for message in messages
    ]
    return cleaned[0] if single else cleaned


class ToolResultMiddleware(ToolErrorMiddleware):
    """复用官方异常传播，只校正工具执行状态并保留控制流。"""

    def __init__(self) -> None:
        """将明确可恢复的异常分类交给官方中间件。"""
        super().__init__(on_error=format_tool_error)

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
    ) -> ToolMessage | Command:
        """转换预期错误并整理返回，Command 仅替换消息字段。

        Args:
            request: 当前工具请求。
            handler: 预检及工具执行入口。

        Returns:
            保留调用标识、artifact 和 Command 控制语义的结果。

        Raises:
            Exception: 未在 format_tool_error 中列出的异常原样传播。
        """
        result = await super().awrap_tool_call(request, handler)
        if isinstance(result, ToolMessage):
            return normalize_tool_result(result)
        if isinstance(result.update, dict) and "messages" in result.update:
            update = {
                **result.update,
                "messages": normalize_messages(result.update["messages"]),
            }
            return replace(result, update=update)
        if isinstance(result.update, (list, tuple)):
            # 保留同一字段的多次更新，不能先转成 dict 再丢掉 reducer 所需的重复项。
            update = [
                (
                    key,
                    normalize_messages(value),
                )
                if key == "messages"
                else (key, value)
                for key, value in result.update
            ]
            return replace(result, update=update)
        return result
