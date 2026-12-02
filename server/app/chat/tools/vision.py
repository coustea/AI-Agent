"""视觉审核工具：按配置构建，未配置视觉模型时返回 None。"""

from __future__ import annotations

import asyncio
import base64
import mimetypes
from pathlib import Path
from urllib.parse import unquote, urlsplit

from langchain_core.exceptions import (
    ModelAPIError,
    ModelConnectionError,
    ModelRateLimitError,
    ModelTimeoutError,
)
from langchain_core.messages import HumanMessage
from langchain_core.tools import BaseTool, ToolException, tool

from app.chat.middleware.tokens import AuxiliaryModelTokens
from app.chat.messages import extract_message_text
from app.config import AppSettings

# 视觉模型接口的临时失败：限流、超时、连接中断都可以有限重试。
_RETRY_ERRORS = (
    ModelRateLimitError,
    ModelTimeoutError,
    ModelConnectionError,
    ModelAPIError,
    TimeoutError,
)

# 进程级并发闸门按配置上限复用，避免多个 Worker 同时压满视觉模型接口。
_SEMAPHORES: dict[int, asyncio.Semaphore] = {}


def vision_semaphore(limit: int) -> asyncio.Semaphore:
    """按并发上限获取共享闸门，同一进程内相同上限复用同一个实例。

    Args:
        limit: 允许同时发起的视觉请求数。

    Returns:
        该上限对应的信号量。
    """
    semaphore = _SEMAPHORES.get(limit)
    if semaphore is None:
        semaphore = asyncio.Semaphore(limit)
        _SEMAPHORES[limit] = semaphore
    return semaphore


def build_vision_review(cfg: AppSettings) -> BaseTool | None:
    """按视觉模型配置构建图片审核工具。

    Args:
        cfg: 运行配置。

    Returns:
        视觉审核工具；缺少视觉模型凭据时返回 None。
    """
    vision = cfg.agent.vision
    if not (vision.api_key and vision.base_url and vision.model):
        return None

    # 独立客户端：审核与主对话模型分离，避免思考开关和输出预算互相影响。
    from langchain_openai import ChatOpenAI

    client = ChatOpenAI(
        model=vision.model,
        callbacks=[AuxiliaryModelTokens("review")],
        api_key=vision.api_key,
        base_url=vision.base_url.rstrip("/"),
        temperature=0.2,
        max_tokens=vision.max_tokens,
        timeout=vision.timeout,
        max_retries=0,  # 重试统一由本工具控制，避免与 SDK 叠加。
    )
    semaphore = vision_semaphore(vision.max_concurrency)

    def to_image_input(image_url: str) -> str:
        """把工作区图片转换为供应商可识别的内联图片数据。

        Args:
            image_url: 本地路径、file URL 或远程 HTTP(S) 地址。

        Returns:
            远程地址原样返回，本地文件转换为 data URL。
        """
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
        encoded = base64.b64encode(path.read_bytes()).decode("ascii")
        return f"data:{mime};base64,{encoded}"

    @tool
    async def review(image_url: str, prompt: str) -> str:
        """使用视觉模型检查图片，用于校验生成图表的版式、文字与视觉效果。

        Args:
            image_url: 工作区内的图片路径，或远程 HTTP/HTTPS 图片地址。
            prompt: 需要视觉模型检查的具体内容与判定标准。

        Returns:
            视觉模型的检查结论。

        Raises:
            ToolException: 有限重试后视觉服务仍不可用。
        """
        # 只转换一次图片，重试复用同一份编码结果。
        payload = await asyncio.to_thread(to_image_input, image_url)
        last: Exception | None = None
        for attempt in range(vision.max_retries + 1):
            try:
                async with semaphore:
                    response = await client.ainvoke([
                        HumanMessage(content=[
                            {"type": "image_url", "image_url": {"url": payload}},
                            {"type": "text", "text": prompt},
                        ])
                    ])
                text = extract_message_text(response.content).strip()
                if text:
                    return text
                last = ModelAPIError("视觉模型未返回有效内容")
            except _RETRY_ERRORS as exc:
                last = exc
            if attempt < vision.max_retries:
                # 限流退避：0.5s、1s、2s…，上限 4s，避免重试风暴继续压满接口。
                await asyncio.sleep(min(0.5 * 2 ** attempt, 4))
        raise ToolException(
            f"视觉模型暂时不可用（{type(last).__name__}）：{str(last).splitlines()[0][:200]}。"
            "该图片未完成审核；已生成的产物不受影响，可稍后重试或改用其他检查方式。"
        )

    return review
