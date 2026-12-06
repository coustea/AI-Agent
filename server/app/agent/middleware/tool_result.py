"""处理工具回执中的可恢复错误和媒体文件。"""

import asyncio
import base64
import mimetypes
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import uuid4

from langchain.agents.middleware.types import AgentMiddleware, ToolCallRequest
from langchain_core.exceptions import ModelAPIError, ModelConnectionError, ModelRateLimitError, ModelTimeoutError
from langchain_core.messages import BaseMessage, ToolMessage, convert_to_messages
from langchain_core.tools import ToolException
from langgraph.types import Command
from mcp import MCPError
from pydantic import ValidationError

from app.agent.model import ModelOutputTruncatedError, ModelProtocolError
from app.agent.tokens import replace_message
from app.logger import error_reason, log_exception
from app.workspace import safe_join, write_atomic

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


async def store_tool_media[MessageT: BaseMessage](
    message: MessageT, workspace_dir: Path,
) -> MessageT:
    """将外部工具的内联媒体保存为会话文件，图状态仅保留路径。"""
    content = message.content
    if isinstance(content, list):
        blocks: list[str | dict[str, Any]] = []
        for block in content:
            if (not isinstance(block, dict) or block.get("type") not in {"image", "file"}
                    or block.get("extras", {}).get("stored")):
                blocks.append(block)
                continue
            mime = block.get("mime_type") or "application/octet-stream"
            if "base64" in block:
                extension = mimetypes.guess_extension(mime) or ".bin"
                stored = f".temp/tool-media/{uuid4().hex}{extension}"
                await asyncio.to_thread(
                    write_atomic, safe_join(workspace_dir, stored),
                    base64.b64decode(block["base64"]),
                )
                url = "/" + stored
            else:
                stored = url = block["url"]
            ref = {"stored": stored, "filename": Path(stored).name,
                   "kind": block["type"], "mime": mime}
            if block["type"] == "image":
                blocks.append({"type": "image", "url": url, "mime_type": mime, "extras": ref})
            else:
                blocks.append({"type": "text", "text": f"工具文件：{url}", "extras": ref})
        content = blocks
    updates: dict[str, Any] = {}
    if content != message.content:
        updates["content"] = content
    if (isinstance(message, ToolMessage) and isinstance(message.artifact, dict)
            and "structured_content" in message.artifact):
        # MCP artifact 不参与推理或界面展示，不重复保存可能含二进制的原始回执。
        updates["artifact"] = None
    return replace_message(message, **updates) if updates else message


class ToolMediaMiddleware(AgentMiddleware):
    """统一处理普通工具回执和 Command 中的媒体。"""

    def __init__(self, workspace_dir: Path) -> None:
        """保存当前会话的媒体落盘目录。"""
        self.workspace_dir = workspace_dir

    async def awrap_tool_call(
        self, request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
    ) -> ToolMessage | Command:
        """将最终工具结果中的二进制转换为会话文件引用。"""
        result = await handler(request)
        if isinstance(result, ToolMessage):
            return await store_tool_media(result, self.workspace_dir)
        updates = dict(result.update or ())
        if "messages" in updates:
            value = updates["messages"]
            messages = convert_to_messages([value] if isinstance(value, (BaseMessage, dict)) else value)
            updates["messages"] = [
                await store_tool_media(message, self.workspace_dir) for message in messages
            ]
            return replace(result, update=updates)
        return result
