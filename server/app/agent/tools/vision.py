"""review 工具：把本地图片或远程 URL 连同提示词交给视觉模型分析。"""

from __future__ import annotations

import asyncio
import base64
import mimetypes

from langchain_core.messages import HumanMessage
from langchain_core.tools import ToolException, tool

from app.agent.sandbox import resolve_workspace_path
from app.agent.execution.contracts import current_role, require_run_context
from app.agent.model.client import build_model, close_model_client
from app.agent.model.runtime import suppress_model_usage
from app.core.config import settings


@tool
async def review(url: str, prompt: str) -> str:
    """分析图片内容（识别文字公式、检查图表/排版/关键帧等），需要看图时调用。

    Args:
        url: 图片的本地路径（如 /attachments/a.png）或 HTTP/HTTPS 地址。
        prompt: 希望视觉模型回答的问题或检查要求。

    Returns:
        视觉模型的分析结果。
    """
    try:
        run_ctx = require_run_context()
        runtime = run_ctx.runtime
        if runtime is None:
            raise RuntimeError("当前用户模型运行时不可用")
        target = url.strip()
        if not target:
            raise ValueError("请提供图片原件路径或 HTTP/HTTPS 地址")
        if target[:5].lower() == "data:":
            raise ValueError("请提供图片原件路径或 HTTP/HTTPS 地址")
        if not target.startswith(("http://", "https://")):
            # 本地路径是角色可见的虚拟路径，按当前角色授权根解析后转成 data URL。
            path = resolve_workspace_path(
                target,
                workspace_dir=run_ctx.principal.workspace_dir,
                skills_dir=run_ctx.cfg.skills_dir,
                memory_dir=run_ctx.principal.memory_dir,
                role=current_role(),
            )
            data = await asyncio.to_thread(path.read_bytes)
            mime = mimetypes.guess_type(path.name)[0] or "image/png"
            target = f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"
        cfg = settings.agent.vision
        if not cfg.model:
            raise RuntimeError("视觉模型未配置")
        model = build_model(
            runtime, model=cfg.model, streaming=False, reasoning=run_ctx.reasoning,
        )
        try:
            with suppress_model_usage():
                response = await model.ainvoke([HumanMessage(content=[
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": target}},
                ])])
        finally:
            # 视觉子调用独立借用一个客户端，失败或取消都不能遗留连接。
            await close_model_client(model)
    except Exception as exc:
        # 统一转成工具错误回执，让模型自行换图或改用其他方式，不中止整轮运行。
        raise ToolException(f"图片分析失败：{exc}") from exc
    return str(response.text).strip() or "视觉模型未返回内容"
