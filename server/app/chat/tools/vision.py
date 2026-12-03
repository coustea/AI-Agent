"""视觉审核工具：直接复用应用级共享 VisionClient，不重复创建模型或并发闸门。"""

from __future__ import annotations

from langchain_core.tools import ToolException, tool

from app.chat.attachments.vision import get_vision_client
from app.config import settings


@tool
async def review(image_url: str, prompt: str) -> str:
    """分析图片、识别文字或审核图表；文本模型需要看图时必须先调用本工具。

    Args:
        image_url: 工作区内的图片路径，或远程 HTTP/HTTPS 图片地址。
        prompt: 需要视觉模型检查的具体内容与判定标准。

    Returns:
        视觉模型的检查结论。

    Raises:
        ToolException: 有限重试后视觉服务仍不可用。
    """
    try:
        vision = get_vision_client(settings.agent.vision)
        return await vision.review_image(image_url, prompt)
    except Exception as exc:
        reason = str(exc).strip().splitlines()
        raise ToolException(
            f"视觉模型暂时不可用（{type(exc).__name__}）：{reason[0][:200] if reason else '底层未提供详细消息'}。"
            "该图片未完成审核；已生成的产物不受影响，可稍后重试或改用其他检查方式。"
        ) from exc
