"""纯文本主模型使用的图片描述客户端。"""

from __future__ import annotations

import asyncio
import base64

from langchain_core.messages import HumanMessage
from langchain_openai import ChatOpenAI

from app.chat.middleware.tokens import AuxiliaryModelTokens
from app.chat.messages import extract_message_text
from app.config import VisionSettings, settings
from app.chat.prompt import load_prompt, build_xml_block


class VisionClient:
    """使用独立视觉模型生成可跨问题复用的通用图片描述。"""

    def __init__(self, cfg: VisionSettings | None = None) -> None:
        cfg = cfg or settings.agent.vision
        self.cfg = cfg
        self._model: ChatOpenAI | None = None
        self._semaphore = asyncio.Semaphore(cfg.max_concurrency)

        if cfg.api_key and cfg.base_url and cfg.model:
            self._model = ChatOpenAI(
                model=cfg.model,
                callbacks=[AuxiliaryModelTokens("attachment_vision")],
                api_key=cfg.api_key,
                base_url=cfg.base_url.rstrip("/"),
                temperature=0.2,
                max_tokens=cfg.max_tokens,
                timeout=cfg.timeout,
                max_retries=cfg.max_retries,
            )

    @property
    def enabled(self) -> bool:
        return self._model is not None

    async def analyze_image(self, data: bytes, mime: str, filename: str) -> str:
        """生成通用描述，不绑定某一轮问题，结果可以安全缓存到附件记录。"""
        if self._model is None:
            raise RuntimeError("视觉模型未配置，请检查 config.yaml 中的 agent.vision")
        if not data:
            raise ValueError("图片内容为空")

        data_url = f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"
        prompt = load_prompt("tasks/vision").body + "\n" + build_xml_block("image_context", filename=filename)

        message = HumanMessage(content=[
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": data_url}},
        ])
        async with self._semaphore:
            try:
                response = await self._model.ainvoke([message])
            except Exception as exc:
                exc.add_note(f"{filename} 视觉解析使用 {self.cfg.model}，时限 {self.cfg.timeout:g} 秒")
                raise

        result = extract_message_text(response.content).strip()
        if not result:
            raise ValueError("视觉模型未返回有效内容")
        return result
