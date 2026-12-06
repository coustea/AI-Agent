"""模型请求使用的图片编码，编码缓存只在本轮内存中存在。"""

from __future__ import annotations

import base64
import hashlib
import mimetypes
from pathlib import Path
from typing import TYPE_CHECKING

from app.config import settings

if TYPE_CHECKING:
    from app.agent.messages import TurnImageState


def load_image_data_url(
    path: Path,
    *,
    mime: str | None = None,
    sha256: str | None = None,
    max_bytes: int | None = None,
    cache: TurnImageState | None = None,
) -> str:
    """统一读取本地图片原件并编码为 data URL，在有界单轮缓存内复用编码结果。"""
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
        digest, data_url = cached
        if sha256 is not None and digest != sha256:
            raise ValueError("图片原件 SHA-256 校验失败")
        return data_url
    data = resolved.read_bytes()
    if not data or len(data) > limit:
        raise ValueError("图片为空或超过配置的大小限制")
    digest = hashlib.sha256(data).hexdigest()
    if sha256 is not None and digest != sha256:
        raise ValueError("图片原件 SHA-256 校验失败")
    data_url = f"data:{resolved_mime};base64,{base64.b64encode(data).decode('ascii')}"
    if cache is not None:
        if len(cache.encoded) >= 16:
            cache.encoded.pop(next(iter(cache.encoded)), None)
        cache.encoded[cache_key] = (digest, data_url)
    return data_url
