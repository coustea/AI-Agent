"""按需图片分析客户端，复用底层连接、并发闸门与限流重试策略。"""

from __future__ import annotations

import asyncio
import base64
import mimetypes
import time
from functools import cache
from pathlib import Path
from urllib.parse import unquote, urlsplit
from uuid import UUID, uuid4

from langchain_core.exceptions import ModelAPIError
from langchain_core.messages import HumanMessage
from loguru import logger

from app.chat.messages import extract_message_text
from app.chat.middleware.tokens import AuxiliaryModelTokens
from app.chat.model import RETRY_ERRORS
from app.config import VisionSettings
from app.logger import CURRENT_CALL_ID, error_reason, log_exception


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
    """由图片分析工具按配置复用的视觉客户端。"""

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
            call_id = str(uuid4())
            started = time.monotonic()
            call_log = logger.bind(agent="vision", call_id=call_id, parent_call_id=CURRENT_CALL_ID.get())
            call_log.info(
                "视觉请求开始 model={} base_url={} attempt={}/{} timeout={}s temperature={} max_tokens={}",
                self.cfg.model, self.cfg.base_url, attempt + 1, self.cfg.max_retries + 1,
                self.cfg.timeout, self.cfg.temperature, self.cfg.max_tokens,
            )
            try:
                async with self._semaphore:
                    wait_ms = int((time.monotonic() - started) * 1000)
                    response = await self._model.ainvoke([message], config={"run_id": UUID(call_id)})
                result = extract_message_text(response.content).strip()
                if result:
                    call_log.info("视觉请求完成 elapsed_ms={} queue_ms={} output_chars={}",
                                  int((time.monotonic() - started) * 1000), wait_ms, len(result))
                    return result
                raise ModelAPIError("视觉模型未返回有效内容")
            except Exception as exc:
                retry = isinstance(exc, RETRY_ERRORS) and attempt < self.cfg.max_retries
                delay = min(0.5 * 2 ** attempt, 4) if retry else 0
                log_exception(
                    exc, "视觉请求失败 model={} attempt={}/{} elapsed_ms={} retry={} retry_delay={}s；原因：{}",
                    self.cfg.model, attempt + 1, self.cfg.max_retries + 1,
                    int((time.monotonic() - started) * 1000), retry, delay, error_reason(exc),
                    level="WARNING" if retry else "ERROR", agent="vision", call_id=call_id,
                    parent_call_id=CURRENT_CALL_ID.get(),
                )
                if not isinstance(exc, RETRY_ERRORS):
                    raise
                last = exc
            if attempt < self.cfg.max_retries:
                await asyncio.sleep(delay)

        assert last is not None
        last.add_note(f"视觉解析使用 {self.cfg.model}，时限 {self.cfg.timeout:g} 秒")
        raise last

    async def review_image(self, image_url: str, prompt: str) -> str:
        """按给定审核标准检查工作区图片或远程图片，并返回审核结论。"""
        payload = await asyncio.to_thread(_resolve_image_input, image_url)
        return await self._invoke_with_retry(payload, prompt)
