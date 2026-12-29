"""review 工具：把本地图片或远程 URL 连同提示词交给视觉模型分析。"""

from __future__ import annotations

import asyncio
import base64
import mimetypes
from pathlib import Path

from langchain.agents.middleware.model_call_limit import ModelCallLimitExceededError
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.tools import ToolException, tool
from langgraph.errors import GraphBubbleUp

from app.agent.sandbox import SandboxPolicy
from app.agent.execution.contracts import AgentRunContext, require_run_context
from app.agent.llm import create_chat_model, resolve_model

# 这些异常代表任务已终止或图正在非正常退出，不能被图片分析工具的恢复式工具错误吞掉。
_TERMINAL_VISION_ERRORS = (ModelCallLimitExceededError, GraphBubbleUp)


def _resolve_review_image(target: str, run_ctx: AgentRunContext) -> Path:
    """统一复用 SandboxPolicy 解析 review 本地图片虚拟路径，拒绝宿主机绝对路径与越界访问。"""
    policy = (
        run_ctx.backend.default.policy
        if run_ctx.backend is not None
        else SandboxPolicy.from_settings(run_ctx.principal, run_ctx.cfg)
    )
    checked = policy.resolve_file_path(target)
    if not checked.is_file():
        raise FileNotFoundError(f"图片文件不存在或不是普通文件：{target}")
    return checked


@tool
async def review(url: str, prompt: str) -> str:
    """分析图片内容：按 prompt 要求查看本地图片或 HTTP/HTTPS 地址并返回结果。

    可用于读取图片中的文字、表格、数值与结构，描述画面内容，或检查可见问题；
    可按需多次调用或并行分析多张图片，单轮运行内最多同时 5 个 review，
    并发闸门只排队等待，不设置总次数限制。消息中仅提供图片路径与指引时，需通过本工具获取图片内容。
    文档交付前的视觉缺陷检查应先完成文本、结构与几何校验，避免用视觉模型代替可判定的确定性检查。

    Args:
        url: 图片的工作区相对路径（如 attachments/a.png）或 HTTP/HTTPS 地址。
        prompt: 希望视觉模型回答的问题或分析要求。

    Returns:
        视觉模型的分析结果。
    """
    try:
        run_ctx = require_run_context()
        target = url.strip()
        if not target:
            raise ValueError("请提供图片原件路径或 HTTP/HTTPS 地址")
        if target[:5].lower() == "data:":
            raise ValueError("请提供图片原件路径或 HTTP/HTTPS 地址")
        image_path: Path | None = None
        if not target.startswith(("http://", "https://")):
            image_path = _resolve_review_image(target, run_ctx)
        # 固定使用 config.yaml 配置的视觉模型，启动阶段已校验存在性与图片输入能力。
        vision_spec = resolve_model(run_ctx.cfg.agent.vision.model)
        async with run_ctx.review_slots:
            if image_path is not None:
                data = await asyncio.to_thread(image_path.read_bytes)
                mime = mimetypes.guess_type(image_path.name)[0] or "image/png"
                target = f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"
            model = create_chat_model(
                vision_spec,
                streaming=False,
                reasoning="off",
                run_id=run_ctx.run_id,
            )
            response = await model.ainvoke([
                SystemMessage(
                    content=(
                        "你是图片分析助手。严格按用户要求查看图片并用中文简洁准确回答："
                        "需要读取内容时准确识别并转录文字、表格、数值与结构；"
                        "需要描述时客观说明画面内容、对象、布局与关系；"
                        "需要检查时只报告实际可见的问题（乱码、空白字形、裁切、溢出、重叠、内容缺失、可读性等），"
                        "未发现问题时明确说明。"
                    ),
                ),
                HumanMessage(content=[
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": target}},
                ]),
            ])
    except (asyncio.CancelledError, *_TERMINAL_VISION_ERRORS):
        # 取消与已有终态异常原样向上传播，避免被工具错误包装成可无限重试的回执。
        raise
    except Exception as exc:
        # 参数、路径或模型调用失败以可恢复工具回执返回，由 Agent 决定是否修正后重试。
        raise ToolException(f"图片分析失败：{exc}") from exc
    return str(response.text).strip() or "视觉模型未返回内容"
