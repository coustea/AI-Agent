"""模型请求使用的图片编码，编码缓存只在本轮内存中存在。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import mimetypes
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from deepagents.backends import CompositeBackend
from langchain_core.messages import BaseMessage
from langgraph.config import get_config

from app.agent.harness.context.tokens import IMAGE_CAPTION_FLAG, replace_message
from app.agent.runtime.backend import resolve_target
from app.agent.runtime.contracts import AttachmentResolver
from app.core.config import settings

# 内容块携带附件内容的显式状态：仅 full / excerpt 代表模型直接收到了可分析正文。
CONTENT_FULL = "full"
CONTENT_EXCERPT = "excerpt"
CONTENT_REFERENCE = "reference"
CONTENT_UNAVAILABLE = "unavailable"
CONTENT_READABLE_STATES = frozenset({CONTENT_FULL, CONTENT_EXCERPT})


@dataclass
class TurnAttachmentState:
    """单轮图片编码缓存、附件解析缓存及按智能体作用域隔离的已读附件集合，任务结束释放。"""

    encoded: dict[tuple[str, int, int, str], tuple[str, str]] = field(default_factory=dict)
    accessed_by_scope: dict[str, set[str]] = field(default_factory=dict)
    resolved: dict[tuple[int, str], str | None] = field(default_factory=dict)

    def clear(self) -> None:
        """释放单轮运行产生的全部临时缓存。"""
        self.encoded.clear()
        self.accessed_by_scope.clear()
        self.resolved.clear()

    def mark_accessed(self, scope_key: str, attachment_id: str) -> None:
        """记录指定智能体作用域在本轮实际读取过的附件 ID。"""
        if attachment_id:
            self.accessed_by_scope.setdefault(scope_key, set()).add(attachment_id)

    def accessed_for(self, scope_key: str) -> frozenset[str]:
        """返回指定智能体作用域本轮实际读取过的附件 ID 集合。"""
        return frozenset(self.accessed_by_scope.get(scope_key, ()))


async def resolve_attachment_cached(
    ref_or_id: str,
    resolve_attachment: AttachmentResolver | None,
    state: TurnAttachmentState | None = None,
) -> str | None:
    """在单轮状态内缓存附件解析结果，避免同一轮次重复异步查库。"""
    key = ref_or_id.strip().lstrip("/")
    if not key or resolve_attachment is None:
        return None
    active_state = state if state is not None else TURN_ATTACHMENT_STATE.get()
    if active_state is None:
        return await resolve_attachment(key)
    cache_key = (id(resolve_attachment), key)
    if cache_key in active_state.resolved:
        return active_state.resolved[cache_key]
    matched = await resolve_attachment(key)
    active_state.resolved[cache_key] = matched
    return matched


TURN_ATTACHMENT_STATE: ContextVar[TurnAttachmentState | None] = ContextVar(
    "turn_attachment_state", default=None,
)


def current_agent_scope(agent_name: str) -> str:
    """按当前智能体名和子代理调用 ID 构造本轮已读附件隔离键。"""
    try:
        parent_call_id = get_config().get("metadata", {}).get("lc_subagent_tool_call_id")
    except (KeyError, RuntimeError):
        parent_call_id = None
    return f"{agent_name}:{parent_call_id or 'root'}"


def mark_current_attachment_accessed(agent_name: str, attachment_id: str) -> None:
    """向当前运行态记录该智能体本轮已实际读取指定附件（读取本身不生成分析记录）。"""
    state = TURN_ATTACHMENT_STATE.get()
    if state is not None and attachment_id:
        state.mark_accessed(current_agent_scope(agent_name), attachment_id)


def image_source(value: object) -> str:
    """规范化原件地址，仅允许可在消息中保存的路径或网络引用。"""
    if isinstance(value, str):
        source = value.strip()
        if source and source[:5].lower() != "data:":
            return source
    raise ValueError("请提供图片原件路径或 HTTP/HTTPS 地址")


def image_block(ref: dict[str, Any]) -> dict[str, Any]:
    """从原件引用构建可保存的图片消息块，上传附件和工具图片共用。"""
    stored = ref["stored"]
    url = stored if stored.startswith(("http://", "https://")) else "/" + stored.lstrip("/")
    return {"type": "image", "url": url, "mime_type": ref["mime"], "extras": ref}


def attachment_reference(ref: dict[str, Any]) -> str:
    """根据附件元数据提供原件与提取文本的阅读入口，不猜测图片内容。"""
    stored = ref["stored"]
    location = stored if stored.startswith(("http://", "https://")) else "/" + stored.lstrip("/")
    parts = [f"附件：{ref['filename']}"]
    if ref.get("attachment_id"):
        parts.append(f"attachment_id={ref['attachment_id']}")
    parts.append(f"原件：{location}")
    if ref.get("extracted_path"):
        parts.append(f"提取全文：/{ref['extracted_path'].lstrip('/')}")
    if ref.get("content_state") == CONTENT_EXCERPT:
        parts.append("此前消息仅展示按当时问题检索的局部片段，追问其他章节请调用 search_document 或读取全文")
    return "；".join(parts) + "。"


def reference_images(content: str | list[str | dict[str, Any]]) -> str | list[str | dict[str, Any]]:
    """将图片块和局部文档片段幂等地替换为稳定原件/全文引用，并移除单次请求的图片身份块。"""
    if isinstance(content, str):
        return content
    projected: list[str | dict[str, Any]] | None = None
    for index, block in enumerate(content):
        if not isinstance(block, dict):
            if projected is not None:
                projected.append(block)
            continue
        ref = block.get("extras")
        if (
            block.get("type") == "text"
            and isinstance(ref, dict)
            and ref.get(IMAGE_CAPTION_FLAG)
        ):
            if projected is None:
                projected = list(content[:index])
            continue
        if (
            isinstance(ref, dict)
            and ref.get("stored")
            and (
                block.get("type") == "image"
                or (block.get("type") == "text" and ref.get("content_state") == CONTENT_EXCERPT)
            )
        ):
            if projected is None:
                projected = list(content[:index])
            clean_ref = {**ref, "content_state": CONTENT_REFERENCE}
            projected.append({
                "type": "text",
                "text": attachment_reference(ref),
                "extras": clean_ref,
            })
            continue
        if projected is not None:
            projected.append(block)
    return projected if projected is not None else content


def _image_identity_caption(ref: dict[str, Any], attachment_id: str) -> str:
    """为即将发送给模型的图片构造紧凑身份标识，避免模型看完像素后仍需额外查 ID。"""
    stored = "/" + str(ref.get("stored", "")).lstrip("/")
    filename = str(ref.get("filename") or Path(stored).name)
    image_index = ref.get("image_index")
    block_index = ref.get("block_index")
    if isinstance(image_index, int) and isinstance(block_index, int):
        return (
            f"[本轮图片 #{image_index}（块位置={block_index}）"
            f" | attachment_id={attachment_id} | 文件名={filename} | 路径={stored}]"
        )
    return f"[已读图片 | attachment_id={attachment_id} | 文件名={filename} | 路径={stored}]"


def encode_image(
    path: Path,
    *,
    mime: str | None = None,
    sha256: str | None = None,
    cache: TurnAttachmentState | None = None,
) -> tuple[str, str]:
    """读取图片并返回 MIME 与 Base64 正文，单轮内复用同一份编码。"""
    resolved = path.resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"图片不存在: {resolved}")
    stat = resolved.stat()
    limit = settings.chat.max_attachment_bytes
    if stat.st_size <= 0 or stat.st_size > limit:
        raise ValueError("图片为空或超过配置的大小限制")
    resolved_mime = mime or mimetypes.guess_type(resolved.name)[0]
    if not resolved_mime or not resolved_mime.startswith("image/"):
        raise ValueError("目标文件不是支持的图片类型")
    cache_key = (str(resolved), stat.st_mtime_ns, stat.st_size, resolved_mime)
    if cache is not None and (cached := cache.encoded.get(cache_key)) is not None:
        digest, encoded = cached
        if sha256 is not None and digest != sha256:
            raise ValueError("图片原件 SHA-256 校验失败")
        return resolved_mime, encoded
    data = resolved.read_bytes()
    if not data or len(data) > limit:
        raise ValueError("图片为空或超过配置的大小限制")
    digest = hashlib.sha256(data).hexdigest()
    if sha256 is not None and digest != sha256:
        raise ValueError("图片原件 SHA-256 校验失败")
    encoded = base64.b64encode(data).decode("ascii")
    if cache is not None:
        if len(cache.encoded) >= 16:
            cache.encoded.pop(next(iter(cache.encoded)), None)
        cache.encoded[cache_key] = (digest, encoded)
    return resolved_mime, encoded


async def _resolve_image_attachment_id(
    ref: dict[str, Any],
    resolve_attachment: AttachmentResolver | None,
    state: TurnAttachmentState | None = None,
) -> str | None:
    """解析本地图片块对应的已发送附件 ID；外部网络图片或未发送文件返回 None。"""
    stored = str(ref.get("stored") or "")
    if not stored or stored.startswith(("http://", "https://")):
        return None
    raw_aid = ref.get("attachment_id")
    if isinstance(raw_aid, str) and raw_aid:
        return (
            await resolve_attachment_cached(raw_aid, resolve_attachment, state)
            if resolve_attachment is not None
            else raw_aid
        )
    return await resolve_attachment_cached(stored, resolve_attachment, state)


def _is_caption_for(block: Any, attachment_id: str) -> bool:
    """判断前序块是否已为指定附件生成的图片身份说明块，保证文本定稿幂等。"""
    return (
        isinstance(block, dict)
        and block.get("type") == "text"
        and isinstance(block.get("extras"), dict)
        and bool(block["extras"].get(IMAGE_CAPTION_FLAG))
        and block["extras"].get("attachment_id") == attachment_id
    )


async def materialize_model_text(
    messages: list[BaseMessage],
    *,
    resolve_attachment: AttachmentResolver | None = None,
) -> list[BaseMessage]:
    """在预算判断与最终估值前定稿所有实际发送的文本（含图片身份说明），不读取图片字节。"""
    state = TURN_ATTACHMENT_STATE.get()
    prepared = messages
    for index, message in enumerate(messages):
        if isinstance(message.content, str):
            continue
        new_blocks: list[Any] | None = None
        for position, block in enumerate(message.content):
            if not isinstance(block, dict) or block.get("type") != "image":
                if new_blocks is not None:
                    new_blocks.append(block)
                continue
            ref = block.get("extras")
            if not isinstance(ref, dict):
                if new_blocks is not None:
                    new_blocks.append(block)
                continue
            prev_block = new_blocks[-1] if new_blocks is not None else (
                message.content[position - 1] if position > 0 else None
            )
            existing_aid = ref.get("attachment_id")
            if isinstance(existing_aid, str) and existing_aid and _is_caption_for(prev_block, existing_aid):
                # 已完成定稿且前序身份说明匹配，零异步开销直接跳过。
                if new_blocks is not None:
                    new_blocks.append(block)
                continue
            attachment_id = await _resolve_image_attachment_id(ref, resolve_attachment, state)
            if not attachment_id:
                if new_blocks is not None:
                    new_blocks.append(block)
                continue
            already_captioned = _is_caption_for(prev_block, attachment_id)
            if already_captioned and ref.get("attachment_id") == attachment_id:
                if new_blocks is not None:
                    new_blocks.append(block)
                continue
            if new_blocks is None:
                new_blocks = list(message.content[:position])
            if not already_captioned:
                new_blocks.append({
                    "type": "text",
                    "text": _image_identity_caption(ref, attachment_id),
                    "extras": {"attachment_id": attachment_id, IMAGE_CAPTION_FLAG: True},
                })
            if ref.get("attachment_id") != attachment_id:
                block = {**block, "extras": {**ref, "attachment_id": attachment_id}}
            new_blocks.append(block)
        if new_blocks is not None:
            if prepared is messages:
                prepared = list(messages)
            # 仅使插入了图片身份说明的该条消息缓存失效，其余消息继续复用已有文本估值。
            prepared[index] = replace_message(message, content=new_blocks)
    return prepared


async def encode_model_messages(
    messages: list[BaseMessage],
    backend: CompositeBackend,
    *,
    agent_name: str = "tutor",
    resolve_attachment: AttachmentResolver | None = None,
    materialize: bool = True,
) -> list[BaseMessage]:
    """仅在最终请求副本中编码选中图片、登记实际已读附件并剥离内部元数据，不再追加文本。"""
    if materialize:
        messages = await materialize_model_text(messages, resolve_attachment=resolve_attachment)
    state = TURN_ATTACHMENT_STATE.get()
    scope_key = current_agent_scope(agent_name)
    prepared = messages
    for index, message in enumerate(messages):
        if isinstance(message.content, str):
            continue
        new_blocks: list[Any] | None = None
        for position, block in enumerate(message.content):
            if not isinstance(block, dict):
                if new_blocks is not None:
                    new_blocks.append(block)
                continue
            if block.get("type") == "image":
                ref = block.get("extras")
                if not isinstance(ref, dict) or not ref.get("stored"):
                    if new_blocks is not None:
                        new_blocks.append(block)
                    continue
                stored = ref["stored"]
                if stored.startswith(("http://", "https://")):
                    encoded = {"type": "image", "url": stored}
                else:
                    path = resolve_target(stored, backend)
                    mime, payload = await asyncio.to_thread(
                        encode_image, path, mime=ref["mime"], sha256=ref.get("sha256"),
                        cache=state,
                    )
                    encoded = {"type": "image", "base64": payload, "mime_type": mime}
                    attachment_id = await _resolve_image_attachment_id(ref, resolve_attachment, state)
                    if state is not None and attachment_id:
                        state.mark_accessed(scope_key, attachment_id)
                if new_blocks is None:
                    new_blocks = list(message.content[:position])
                new_blocks.append(encoded)
            elif "extras" in block:
                ref = block.get("extras")
                # 仅携带实际全文或有效检索片段的文档块才登记为本轮已读；状态说明/纯引用绝不登记。
                if (
                    state is not None
                    and isinstance(ref, dict)
                    and not ref.get(IMAGE_CAPTION_FLAG)
                    and ref.get("kind") != "image"
                    and ref.get("content_state") in CONTENT_READABLE_STATES
                ):
                    raw_aid = ref.get("attachment_id")
                    if isinstance(raw_aid, str) and raw_aid:
                        verified = (
                            await resolve_attachment_cached(raw_aid, resolve_attachment, state)
                            if resolve_attachment is not None
                            else raw_aid
                        )
                        if verified:
                            state.mark_accessed(scope_key, verified)
                encoded = {key: value for key, value in block.items() if key != "extras"}
                if new_blocks is None:
                    new_blocks = list(message.content[:position])
                new_blocks.append(encoded)
            elif new_blocks is not None:
                new_blocks.append(block)
        if new_blocks is not None:
            if prepared is messages:
                prepared = list(messages)
            prepared[index] = message.model_copy(update={"content": new_blocks})
    return prepared
