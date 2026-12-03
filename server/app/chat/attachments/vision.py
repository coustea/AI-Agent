"""统一视觉审核与图片描述客户端：复用同一底层连接、并发闸门与限流重试策略。"""

from __future__ import annotations

import asyncio
import base64
import mimetypes
from functools import cache
from pathlib import Path
from urllib.parse import unquote, urlsplit

from langchain_core.exceptions import ModelAPIError
from langchain_core.messages import HumanMessage

from app.chat.messages import extract_message_text
from app.chat.middleware.tokens import AuxiliaryModelTokens
from app.chat.model import RETRY_ERRORS
from app.chat.prompt import build_xml_block, load_prompt
from app.config import VisionSettings


@cache
def get_vision_client(cfg: VisionSettings) -> VisionClient:
    """按不可变视觉配置延迟加载客户端，并复用连接与并发闸门。"""
    return VisionClient(cfg)


def _encode_image_bytes(data: bytes, mime: str) -> str:
    """将图片原始字节编码为内联 data URL。"""
    return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"


def _resolve_image_input(image_url: str) -> str:
    """将本地路径、file URL 或远程图片地址归一化为供应商可消费的 URL。"""
    if image_url.startswith(("http://", "https://", "data:")):
        return image_url
    if image_url.startswith("file://"):
        parsed = urlsplit(image_url)
        if parsed.netloc not in ("", "localhost"):
            raise ValueError("不支持远程 file URL")
        image_url = unquote(parsed.path)
    path = Path(image_url)
    if not path.is_file():
        raise FileNotFoundError(f"图片不存在: {path}")
    mime = mimetypes.guess_type(path.name)[0] or "image/png"
    return _encode_image_bytes(path.read_bytes(), mime)


class VisionClient:
    """全模块唯一的视觉模型客户端，兼顾附件图片解析与审核工具复用。"""

    def __init__(self, cfg: VisionSettings) -> None:
        """按视觉配置构建共享异步模型客户端与单进程并发闸门。"""
        self.cfg = cfg
        self._model: ChatOpenAI | None = None
        self._semaphore = asyncio.Semaphore(cfg.max_concurrency)

        if cfg.api_key and cfg.base_url and cfg.model:
            from langchain_openai import ChatOpenAI

            self._model = ChatOpenAI(
                model=cfg.model,
                callbacks=[AuxiliaryModelTokens("vision")],
                api_key=cfg.api_key,
                base_url=cfg.base_url.rstrip("/"),
                temperature=cfg.temperature,
                max_tokens=cfg.max_tokens,
                timeout=cfg.timeout,
                max_retries=0,
            )

    async def _invoke_with_retry(
        self,
        image_input: str,
        prompt: str,
        *,
        note_target: str | None = None,
    ) -> str:
        """在共享信号量约束下发起视觉请求，并在可恢复错误时指数退避重试。"""
        if self._model is None:
            raise RuntimeError("视觉模型未配置，请检查 config.yaml 中的 agent.vision")

        message = HumanMessage(content=[
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": image_input}},
        ])
        last: Exception | None = None
        for attempt in range(self.cfg.max_retries + 1):
            try:
                async with self._semaphore:
                    response = await self._model.ainvoke([message])
                result = extract_message_text(response.content).strip()
                if result:
                    return result
                last = ModelAPIError("视觉模型未返回有效内容")
            except RETRY_ERRORS as exc:
                last = exc
            if attempt < self.cfg.max_retries:
                await asyncio.sleep(min(0.5 * 2 ** attempt, 4))

        assert last is not None
        if note_target is not None:
            last.add_note(
                f"{note_target} 视觉解析使用 {self.cfg.model}，时限 {self.cfg.timeout:g} 秒"
            )
        raise last

    async def analyze_image(self, data: bytes, mime: str, filename: str) -> str:
        """生成不绑定特定问题的通用图片描述，结果可缓存到附件记录。"""
        if not data:
            raise ValueError("图片内容为空")
        prompt = (
            load_prompt("tasks/vision").body
            + "\n"
            + build_xml_block("image_context", filename=filename)
        )
        return await self._invoke_with_retry(
            _encode_image_bytes(data, mime),
            prompt,
            note_target=filename,
        )

    async def review_image(self, image_url: str, prompt: str) -> str:
        """按给定审核标准检查工作区图片或远程图片，并返回审核结论。"""
        payload = await asyncio.to_thread(_resolve_image_input, image_url)
        return await self._invoke_with_retry(payload, prompt)
