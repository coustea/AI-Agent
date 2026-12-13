"""将工具回执中的图片和文件转换为工作区引用。"""

import asyncio
import base64
import binascii
import mimetypes
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import uuid4

from langchain.agents.middleware.types import AgentMiddleware, ToolCallRequest
from langchain_core.messages import BaseMessage, ToolMessage, convert_to_messages
from langchain_core.tools import ToolException
from langgraph.types import Command

from app.agent.harness.context.images import CONTENT_REFERENCE, image_block
from app.agent.harness.context.tokens import replace_message
from app.storage.workspace import safe_join, write_atomic


async def store_tool_media[MessageT: BaseMessage](
    message: MessageT, workspace_dir: Path,
) -> MessageT:
    """将外部工具的内联媒体保存为会话文件，图状态仅保留路径。"""
    content = message.content
    if isinstance(content, list):
        blocks: list[str | dict[str, Any]] = []
        for block in content:
            if not isinstance(block, dict):
                blocks.append(block)
                continue
            kind = block.get("type")
            if kind == "image_url":
                kind = "image"
                raw_url = block.get("image_url")
                if isinstance(raw_url, dict):
                    source = str(raw_url.get("url") or "")
                elif isinstance(raw_url, str):
                    source = raw_url
                else:
                    raise ToolException("工具返回的 image_url 媒体块缺少有效地址")
            elif kind in {"image", "file"}:
                source = str(block.get("url") or "")
            else:
                blocks.append(block)
                continue

            encoded = block.get("base64")
            if encoded is None and not source.startswith("data:") and (
                block.get("extras", {}).get("stored") or not source
            ):
                # 原件引用已可直接保存；只有供应商文件 ID 的块由模型适配层处理。
                blocks.append(block)
                continue
            mime = str(block.get("mime_type") or "application/octet-stream").split(";", 1)[0].strip()
            mime = mime or "application/octet-stream"
            if source.startswith("data:"):
                if "," not in source:
                    raise ToolException("工具内联媒体缺少数据分隔符")
                header, encoded = source.split(",", 1)
                if not header.endswith(";base64"):
                    raise ToolException("工具内联媒体必须采用 base64 编码")
                parsed_mime = header[5:-7].split(";", 1)[0].strip()
                mime = parsed_mime or "application/octet-stream"
            if encoded is None:
                stored = url = source
            else:
                if not isinstance(encoded, str):
                    raise ToolException("工具内联媒体 base64 字段必须为字符串")
                try:
                    raw_bytes = base64.b64decode(encoded)
                except (ValueError, binascii.Error) as exc:
                    raise ToolException("工具内联媒体 base64 解码失败") from exc
                extension = mimetypes.guess_extension(mime) or ".bin"
                stored = f".temp/tool-media/{uuid4().hex}{extension}"
                await asyncio.to_thread(
                    write_atomic, safe_join(workspace_dir, stored), raw_bytes,
                )
                url = "/" + stored
            ref = {"stored": stored, "filename": Path(stored).name,
                   "kind": kind, "mime": mime}
            if kind == "image":
                blocks.append(image_block(ref))
            else:
                blocks.append({
                    "type": "text",
                    "text": f"工具文件：{url}",
                    "extras": {**ref, "content_state": CONTENT_REFERENCE},
                })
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
