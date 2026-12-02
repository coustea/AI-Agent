"""在模型调用前把图片引用转换为 image_url，并在单轮执行内复用编码结果。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import re
from collections.abc import Awaitable, Callable
from pathlib import Path

from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.messages import HumanMessage

from app.chat.workspace import safe_join


def _read_image(path: Path, mime: str, sha256: str, max_bytes: int) -> str:
    data = path.read_bytes()
    if not data or len(data) > max_bytes:
        raise ValueError("图片为空或超过配置的大小限制")
    if hashlib.sha256(data).hexdigest() != sha256:
        raise ValueError("图片原件 SHA-256 校验失败")
    encoded = base64.b64encode(data).decode("ascii")
    return f"data:{mime};base64,{encoded}"


class MultimodalInputMiddleware(AgentMiddleware):
    """缓存只属于当前 Agent Graph；Graph 结束后随中间件一起释放。"""

    def __init__(
        self,
        workspace_root: Path,
        max_image_bytes: int,
        *,
        enabled: bool,
    ) -> None:
        self.workspace_root = workspace_root.resolve()
        self.max_image_bytes = max_image_bytes
        self.enabled = enabled
        self._image_cache: dict[tuple[str, str], str] = {}

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        messages = []
        changed = False

        for message in request.messages:
            refs = message.additional_kwargs.get("attachment_refs")
            if not isinstance(message, HumanMessage) or not isinstance(refs, list) or not refs:
                messages.append(message)
                continue

            content = (
                [{"type": "text", "text": message.content}]
                if isinstance(message.content, str)
                else list(message.content)
            )

            if not self.enabled:
                content.append({
                    "type": "text",
                    "text": "当前模型不支持图片输入；请使用支持视觉输入的模型重新提问。",
                })
            else:
                for ref in refs:
                    if not isinstance(ref, dict):
                        raise ValueError("图片附件引用格式无效")

                    stored = ref.get("stored")
                    mime = ref.get("mime")
                    sha256 = ref.get("sha256")
                    if not isinstance(stored, str) or not stored:
                        raise ValueError("图片附件缺少存储路径")
                    if not isinstance(mime, str) or not mime.startswith("image/"):
                        raise ValueError("图片附件 MIME 类型无效")
                    if not isinstance(sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", sha256):
                        raise ValueError("图片附件 SHA-256 无效")

                    key = (sha256, mime)
                    data_url = self._image_cache.get(key)
                    if data_url is None:
                        path = safe_join(self.workspace_root, stored)
                        if not path.is_file():
                            raise FileNotFoundError("图片附件原件不存在")
                        if path.stat().st_size > self.max_image_bytes:
                            raise ValueError("图片附件超过配置的大小限制")
                        data_url = await asyncio.to_thread(
                            _read_image, path, mime, sha256, self.max_image_bytes
                        )
                        self._image_cache[key] = data_url

                    content.append({
                        "type": "image_url",
                        "image_url": {"url": data_url},
                    })

            extra = {
                key: value
                for key, value in message.additional_kwargs.items()
                if key != "attachment_refs"
            }
            messages.append(
                message.model_copy(update={"content": content, "additional_kwargs": extra})
            )
            changed = True

        if not changed:
            return await handler(request)
        return await handler(request.override(messages=messages))
