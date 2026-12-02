"""纯文本主模型使用的图片描述客户端。"""

from __future__ import annotations

import asyncio
import base64

from langchain_core.messages import HumanMessage
from langchain_openai import ChatOpenAI

from app.chat.messages import extract_message_text
from app.config import VisionSettings, settings


class VisionClient:
    """使用独立视觉模型生成可跨问题复用的通用图片描述。"""

    def __init__(self, cfg: VisionSettings | None = None) -> None:
        cfg = cfg or settings.agent.vision
        self._model: ChatOpenAI | None = None
        self._semaphore = asyncio.Semaphore(cfg.max_concurrency)

        if cfg.api_key and cfg.base_url and cfg.model:
            self._model = ChatOpenAI(
                model=cfg.model,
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
        prompt = f"""请对这张图片进行客观、完整的通用描述，供后续回答不同问题时参考。

请尽可能覆盖：
1. 图片类型、整体主题和主要内容。
2. 主体、物体、人物及其位置关系。
3. 图片中清晰可见的文字，尽量按区域完整转录。
4. 图表、表格、流程图中的标题、标签、图例、数据和关系。
5. 可能影响理解的重要细节。

只描述图片中实际可见的信息；无法辨认的文字或细节请明确说明，不要猜测。
文件名：{filename}"""

        message = HumanMessage(content=[
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": data_url}},
        ])
        async with self._semaphore:
            response = await self._model.ainvoke([message])

        result = extract_message_text(response.content).strip()
        if not result:
            raise ValueError("视觉模型未返回有效内容")
        return result
