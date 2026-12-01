"""转换明确可恢复的工具错误，校正执行状态并保留原始返回内容。"""

from __future__ import annotations

import hashlib
import json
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

# 同一调用连续失败的容忍次数；超过后停止重复执行，要求模型改变方式。
REPEAT_FAILURE_LIMIT = 2


def call_signature(call: dict[str, Any]) -> str:
    """生成工具名与参数的稳定签名，用于识别完全重复的失败调用。

    Args:
        call: 当前工具调用。

    Returns:
        十六进制签名；参数无法稳定序列化时回退为工具名。
    """
    try:
        payload = json.dumps([call.get("name"), call.get("args")], sort_keys=True, default=str)
    except (TypeError, ValueError):
        payload = str(call.get("name"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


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
    """复用官方异常传播，只校正工具执行状态并阻止完全重复的失败调用。"""

    def __init__(self) -> None:
        """将明确可恢复的异常分类交给官方中间件，并初始化本轮失败计数。"""
        super().__init__(on_error=format_tool_error)
        # 仅统计本次运行内完全相同的工具调用，图与中间件实例均为单轮独占。
        self._failures: dict[str, int] = {}

    def _repeat_message(self, request: ToolCallRequest) -> ToolMessage | None:
        """在重复失败达到上限时直接返回说明，不再执行同一调用。

        Args:
            request: 当前工具请求。

        Returns:
            阻止执行的错误回执，或 None 表示可以继续执行。
        """
        signature = call_signature(request.tool_call)
        if self._failures.get(signature, 0) < REPEAT_FAILURE_LIMIT:
            return None
        call = request.tool_call
        return ToolMessage(
            content=(
                f"工具 {call['name']} 使用完全相同的参数已连续失败 {REPEAT_FAILURE_LIMIT} 次，本次不再执行。"
                "请先确认失败的真实原因并改变参数或方式；如果问题来自外部服务，"
                "先完成其他可独立推进的步骤，不要重复同一调用。"
            ),
            tool_call_id=call["id"], name=call["name"], status="error",
        )

    def _record(self, request: ToolCallRequest, failed: bool) -> None:
        """按调用签名累计失败次数，成功后清除该签名。"""
        signature = call_signature(request.tool_call)
        if failed:
            self._failures[signature] = self._failures.get(signature, 0) + 1
        else:
            self._failures.pop(signature, None)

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
        if (blocked := self._repeat_message(request)) is not None:
            return blocked
        result = await super().awrap_tool_call(request, handler)
        if isinstance(result, ToolMessage):
            normalized = normalize_tool_result(result)
            self._record(request, normalized.status == "error")
            return normalized
        if isinstance(result.update, dict) and "messages" in result.update:
            update = {
                **result.update,
                "messages": normalize_messages(result.update["messages"]),
            }
            self._record(request, _has_error(update["messages"]))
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
            self._record(
                request,
                any(_has_error(value) for key, value in update if key == "messages"),
            )
            return replace(result, update=update)
        return result


def _has_error(value: Any) -> bool:
    """判断归一化后的消息或消息集合是否包含失败的工具回执。"""
    single = isinstance(value, (BaseMessage, dict))
    messages = convert_to_messages([value] if single else value)
    return any(isinstance(message, ToolMessage) and message.status == "error" for message in messages)
