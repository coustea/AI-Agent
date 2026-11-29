"""多模态图片视觉解析客户端（基于 `models.vision = glm-4.6v-flash`）。

架构角色说明：
- 附件上传阶段（`storage.py`）仅做字节落盘与图片宽高读取，零网络阻塞；
- 当用户真正发出问题时，由 `pipeline.py` 调用本客户端执行「问题驱动」视觉解析，并将解析文本写回
  `attachments.text`，使二轮、三轮追问可直接复用历史解析文本，无需重复发起多模态请求或暴露视觉工具。
"""

from __future__ import annotations

import base64

from langchain_core.messages import HumanMessage
from langchain_openai import ChatOpenAI

from app.chat.messages import extract_message_text
from app.chat.prompt import build_vision_prompt
from app.config import VisionSettings, settings


class VisionClient:
    """无状态多模态视觉模型客户端，未配置凭据时自动降级为 `enabled=False`。"""

    def __init__(self, cfg: VisionSettings | None = None) -> None:
        """按视觉模型配置初始化底层 OpenAI 兼容客户端。"""
        self._cfg = cfg or settings.vision_model
        self._model: ChatOpenAI | None = None
        if self._cfg.api_key and self._cfg.base_url and self._cfg.model_name:
            self._model = ChatOpenAI(
                model=self._cfg.model_name,
                api_key=self._cfg.api_key,
                base_url=self._cfg.base_url.rstrip("/"),
                temperature=0.2,
                max_tokens=self._cfg.max_tokens,
                timeout=self._cfg.timeout,
                max_retries=self._cfg.max_retries,
            )

    @property
    def enabled(self) -> bool:
        """返回视觉模型凭据是否已配置就绪。"""
        return self._model is not None

    async def analyze_image(self, data: bytes, mime: str, filename: str, question: str) -> str:
        """将图片编码为内联 Data URL，结合当轮问题提取全量文字与关键视觉观察。"""
        if self._model is None:
            raise RuntimeError("视觉模型未配置（请检查 config.yaml 中 models.vision）")
        encoded = base64.b64encode(data).decode("ascii")
        data_url = f"data:{mime};base64,{encoded}"
        prompt = build_vision_prompt(filename=filename, question=question)
        # 在同一条多模态消息中发送问题与图片字节，让解析结果对应用户当轮实际关注的内容。
        message = HumanMessage(
            content=[
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": data_url}},
            ]
        )
        try:
            response = await self._model.ainvoke([message])
        except Exception as exc:
            # 只补充实际请求配置，异常仍由附件流程统一记录并决定降级行为。
            exc.add_note(
                f"图片模型：{self._cfg.model_name}；请求超时配置：{self._cfg.timeout:g} 秒；文件：{filename}"
            )
            raise
        return extract_message_text(response.content).strip()
