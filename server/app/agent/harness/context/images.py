"""Harness 图片媒体工具：blob 持久化、稳定附件引用、单轮图片编码与附件解析缓存。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import mimetypes
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from deepagents.backends.protocol import BackendProtocol
from langgraph.config import get_config

from app.agent.runtime.contracts import AttachmentResolver
from app.core.config import settings
from app.core.logger import logger

# 内容块携带附件内容的显式状态：仅 full / excerpt 代表模型直接收到了可分析正文。
CONTENT_FULL = "full"
CONTENT_EXCERPT = "excerpt"
# reference 只提供原件/全文入口，unavailable 表示正文不可读取；两者都不应计入“已读”。
CONTENT_REFERENCE = "reference"
CONTENT_UNAVAILABLE = "unavailable"
CONTENT_READABLE_STATES = frozenset({CONTENT_FULL, CONTENT_EXCERPT})

# 锁定 deepagents 0.7.38 的 Blob 引用键（位于图片内容块顶层，由框架 FilesystemMiddleware 恢复）。
DEEPAGENTS_BLOB_KEY = "deepagents_blob"


@dataclass
class TurnAttachmentState:
    """单轮图片编码缓存、附件解析缓存及按智能体作用域隔离的已读附件集合，任务结束释放。"""

    # 键为 (路径, mtime, 大小, MIME)：文件变化后自然失效，避免同一轮读到旧编码。
    encoded: dict[tuple[str, int, int, str], tuple[str, str]] = field(default_factory=dict)
    # 键为智能体作用域（角色 + 子代理调用 ID），值为本轮实际读取过的附件 ID。
    accessed_by_scope: dict[str, set[str]] = field(default_factory=dict)
    # 键为 (解析器身份, 引用或附件 ID)，缓存本轮重复出现的同一附件查询结果。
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
    """向当前运行态记录该智能体本轮已实际读取指定附件。"""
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


def virtual_path(stored: str) -> str:
    """把工作区相对路径规范为模型可访问的虚拟路径。"""
    return stored if stored.startswith(("http://", "https://")) else "/" + stored.lstrip("/")


def attachment_reference(ref: dict[str, Any]) -> str:
    """根据附件元数据提供原件与提取文本的阅读入口，不猜测图片内容。"""
    location = virtual_path(str(ref["stored"]))
    parts = [f"附件：{ref['filename']}"]
    if ref.get("attachment_id"):
        parts.append(f"attachment_id={ref['attachment_id']}")
    parts.append(f"原件：{location}")
    if ref.get("extracted_path"):
        parts.append(f"提取全文：/{str(ref['extracted_path']).lstrip('/')}")
    if ref.get("content_state") == CONTENT_EXCERPT:
        parts.append("此前消息仅展示按当时问题检索的局部片段，追问其他章节请调用 search_document 或读取全文")
    return "；".join(parts) + "。"


def attachment_reference_block(ref: dict[str, Any], *, text: str | None = None) -> dict[str, Any]:
    """构造带稳定引用元数据的附件文本占位块，供多处引用降级逻辑复用。"""
    return {
        "type": "text",
        "text": text if text is not None else attachment_reference(ref),
        "extras": {**ref, "content_state": CONTENT_REFERENCE},
    }


def attachment_caption(ref: dict[str, Any], *, index: int | None = None) -> str:
    """构造稳定的附件身份说明文本，图片被过滤后模型仍可凭路径调用 review/read_file。"""
    label = f"附件{index}" if index is not None else "附件"
    identifier = f"，attachment_id={ref['attachment_id']}" if ref.get("attachment_id") else ""
    return f"[{label}：{ref['filename']}{identifier}，path={virtual_path(str(ref['stored']))}]"


def blob_path(digest: str) -> str:
    """返回内容寻址 blob 在持久化 Backend 中的统一虚拟路径。"""
    return f"/blobs/{digest}"


def blob_image_block(ref: dict[str, Any], digest: str) -> dict[str, Any]:
    """构造带框架 Blob 引用的图片块；模型请求时由 deepagents 从 Backend 恢复图片。"""
    return {
        "type": "image",
        "mime_type": ref["mime"],
        "extras": ref,
        DEEPAGENTS_BLOB_KEY: digest,
    }


async def persist_image_blob(
    backend: BackendProtocol,
    data: bytes,
    mime: str,
    *,
    sha256: str | None = None,
) -> str | None:
    """把图片字节按 SHA-256 写入持久化 Backend，已存在相同内容时复用，失败返回 None。"""
    if not data:
        raise ValueError("图片为空")
    digest = hashlib.sha256(data).hexdigest()
    if sha256 is not None and digest != sha256:
        raise ValueError("图片原件 SHA-256 校验失败")
    path = blob_path(digest)
    try:
        downloads = await backend.adownload_files([path])
        if downloads:
            existing = downloads[0]
            if getattr(existing, "error", None) is None and getattr(existing, "content", None) is not None:
                if hashlib.sha256(existing.content).hexdigest() == digest:
                    return digest
        uploads = await backend.aupload_files([(path, data)])
        if uploads and getattr(uploads[0], "error", None) is not None:
            logger.bind(phase="media").warning(
                "图片 Blob 写入失败 digest={} mime={} 原因：{}", digest, mime, uploads[0].error,
            )
            return None
    except Exception as exc:  # noqa: BLE001 - 写入失败由调用方降级为附件引用
        logger.bind(phase="media").warning(
            "图片 Blob 写入异常 digest={} mime={} 原因：{}", digest, mime, exc,
        )
        return None
    return digest


def reference_images(content: str | list[str | dict[str, Any]]) -> str | list[str | dict[str, Any]]:
    """将图片块和局部文档片段幂等地替换为稳定原件/全文引用（摘要等纯文本场景使用）。"""
    if isinstance(content, str):
        return content
    projected: list[str | dict[str, Any]] | None = None
    for index, block in enumerate(content):
        if not isinstance(block, dict):
            if projected is not None:
                projected.append(block)
            continue
        ref = block.get("extras")
        is_image = block.get("type") == "image"
        if (
            isinstance(ref, dict)
            and ref.get("stored")
            and (
                is_image
                or (block.get("type") == "text" and ref.get("content_state") == CONTENT_EXCERPT)
            )
        ):
            if projected is None:
                projected = list(content[:index])
            projected.append(attachment_reference_block(ref))
            continue
        if is_image and projected is not None:
            projected.append({"type": "text", "text": "[图片引用已折叠]"})
            continue
        if projected is not None:
            projected.append(block)
    return projected if projected is not None else content


def encode_image(
    path: Path,
    *,
    mime: str | None = None,
    sha256: str | None = None,
    cache: TurnAttachmentState | None = None,
    max_bytes: int | None = None,
) -> tuple[str, str]:
    """读取图片并返回 MIME 与 Base64 正文（review 工具与单轮缓存共用）。"""
    resolved = path.resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"图片不存在: {resolved}")
    stat = resolved.stat()
    limit = settings.chat.max_attachment_bytes if max_bytes is None else max_bytes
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


async def encode_image_file(
    path: Path,
    *,
    mime: str | None = None,
    sha256: str | None = None,
) -> tuple[str, bytes]:
    """在线程中读取图片字节并校验 SHA-256，供初始媒体持久化使用。"""
    def read() -> tuple[str, bytes]:
        """读取并校验本地图片文件。"""
        if not path.is_file():
            raise FileNotFoundError(f"附件原件已丢失：{path.name}")
        data = path.read_bytes()
        if not data or len(data) > settings.chat.max_attachment_bytes:
            raise ValueError("图片为空或超过配置的大小限制")
        resolved_mime = mime or mimetypes.guess_type(path.name)[0]
        if not resolved_mime or not resolved_mime.startswith("image/"):
            raise ValueError("目标文件不是支持的图片类型")
        digest = hashlib.sha256(data).hexdigest()
        if sha256 is not None and digest != sha256:
            raise ValueError("图片原件 SHA-256 校验失败")
        return resolved_mime, data

    return await asyncio.to_thread(read)
