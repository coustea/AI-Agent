"""工具结果媒体适配：进入图状态前持久化图片为 Blob 引用，其他文件保留工作区引用。"""

import asyncio
import base64
import binascii
import mimetypes
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import uuid4

from deepagents.backends import FilesystemBackend
from langchain.agents.middleware.types import AgentMiddleware, ToolCallRequest
from langchain_core.messages import BaseMessage, ToolMessage
from langchain_core.tools import ToolException
from langgraph.types import Command

from app.agent.harness.context.images import (
    CONTENT_REFERENCE,
    DEEPAGENTS_BLOB_KEY,
    attachment_reference_block,
    blob_image_block,
    persist_image_blob,
)
from app.agent.harness.context.messages import extract_command_messages
from app.storage.workspace import safe_join, write_atomic


async def store_tool_media[MessageT: BaseMessage](
    message: MessageT, workspace_dir: Path,
) -> MessageT:
    """把工具回执中的内联图片写入工作区与 Blob，图状态只保留可恢复引用。"""
    content = message.content
    if isinstance(content, list):
        storage = FilesystemBackend(root_dir=workspace_dir)
        blocks: list[str | dict[str, Any]] = []

        def image_refs(meta: dict[str, Any], digest: str, stored: str) -> list[dict[str, Any]]:
            """生成 Blob 图片块与配套的工作区文本引用。"""
            return [
                blob_image_block(meta, digest),
                attachment_reference_block(
                    {**meta, "content_state": CONTENT_REFERENCE},
                    text=f"图片：{meta['filename']}；原件：/{stored}。",
                ),
            ]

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
            ref = block.get("extras") if isinstance(block.get("extras"), dict) else {}
            if kind == "image" and (block.get(DEEPAGENTS_BLOB_KEY) or ref.get("stored")):
                blocks.append(block)
                continue
            if encoded is None and not source.startswith("data:"):
                if kind == "image" and source.startswith(("http://", "https://")):
                    blocks.append(block)
                    blocks.append({
                        "type": "text",
                        "text": f"图片：{Path(source).name or source}；原件：{source}。",
                        "extras": {"stored": source, "filename": Path(source).name or source, "kind": "image", "mime": str(block.get("mime_type") or "image/png"), "content_state": CONTENT_REFERENCE},
                    })
                    continue
                if source and kind == "image":
                    local_path = safe_join(workspace_dir, source.lstrip("/"))
                    if local_path.is_file():
                        raw_bytes = await asyncio.to_thread(local_path.read_bytes)
                        mime = str(block.get("mime_type") or mimetypes.guess_type(local_path.name)[0] or "image/png")
                        digest = await persist_image_blob(storage, raw_bytes, mime)
                        if digest is not None:
                            stored = source.lstrip("/")
                            meta = {"stored": stored, "filename": Path(stored).name, "kind": "image", "mime": mime}
                            blocks.extend(image_refs(meta, digest, stored))
                            continue
                if not source:
                    raise ToolException("工具媒体块缺少地址与内联数据")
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
                await asyncio.to_thread(write_atomic, safe_join(workspace_dir, stored), raw_bytes)
                url = "/" + stored
            meta = {"stored": stored, "filename": Path(stored).name, "kind": kind, "mime": mime}
            if kind == "image":
                digest = await persist_image_blob(storage, raw_bytes, mime) if encoded is not None else None
                if digest is not None:
                    blocks.extend(image_refs(meta, digest, stored))
                else:
                    blocks.append(attachment_reference_block(
                        {**meta, "content_state": CONTENT_REFERENCE},
                        text=f"图片：{meta['filename']}；原件：/{stored}。",
                    ))
            else:
                blocks.append({
                    "type": "text",
                    "text": f"工具文件：{url}",
                    "extras": {**meta, "content_state": CONTENT_REFERENCE},
                })
        content = blocks
    updates: dict[str, Any] = {}
    if content != message.content:
        updates["content"] = content
    if (isinstance(message, ToolMessage) and isinstance(message.artifact, dict)
            and "structured_content" in message.artifact):
        updates["artifact"] = None
    return message.model_copy(update=updates) if updates else message


class ToolMediaMiddleware(AgentMiddleware):
    """统一处理普通工具回执和 Command 中的媒体。"""

    def __init__(self, workspace_dir: Path) -> None:
        """保存当前会话的媒体落盘目录。"""
        self.workspace_dir = workspace_dir

    async def awrap_tool_call(
        self, request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
    ) -> ToolMessage | Command:
        """将最终工具结果中的图片转换为 Blob 引用，文件转换为工作区引用。"""
        result = await handler(request)
        if isinstance(result, ToolMessage):
            return await store_tool_media(result, self.workspace_dir)
        messages = extract_command_messages(result)
        if messages:
            updates = dict(result.update or ())
            updates["messages"] = [
                await store_tool_media(message, self.workspace_dir) for message in messages
            ]
            return replace(result, update=updates)
        return result
