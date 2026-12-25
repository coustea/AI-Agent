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

from app.agent.sandbox import resolve_workspace_path, workspace_mount_roots
from app.agent.execution.contracts import AgentRunContext, current_role, require_run_context
from app.agent.llm import build_model, close_model_client
from app.storage.workspace import UnsafePathError, ensure_single_link, ensure_within

# 这些异常代表任务已终止或图正在非正常退出，不能被图片分析工具的恢复式工具错误吞掉。
_TERMINAL_VISION_ERRORS = (ModelCallLimitExceededError, GraphBubbleUp)


def _resolve_review_image(target: str, run_ctx: AgentRunContext) -> Path:
    """解析 review 的本地图片路径，允许虚拟路径及授权根内绝对路径并拒绝越界访问。"""
    role = current_role()
    workspace_dir = run_ctx.principal.workspace_dir.resolve()
    skills_dir = run_ctx.cfg.skills_dir.resolve()
    memory_dir = run_ctx.principal.memory_dir.resolve()
    mounts = workspace_mount_roots(
        skills_dir=skills_dir, memory_dir=memory_dir, role=role,
    )
    if Path(target).is_absolute():
        allowed_roots = (workspace_dir, *(Path(root).resolve() for root in mounts.values()))
        try:
            checked = ensure_within(Path(target), allowed_roots, follow=True)
        except UnsafePathError:
            # 形如 /output/x、/memory/x、/skills/x 的虚拟挂载路径不是真实宿主绝对路径，交给统一解析器处理。
            checked = None
        if checked is not None:
            ensure_single_link(checked)
            if not checked.is_file():
                raise FileNotFoundError(f"图片文件不存在或不是普通文件：{target}")
            return checked
    return resolve_workspace_path(
        target,
        workspace_dir=workspace_dir,
        skills_dir=skills_dir,
        memory_dir=memory_dir,
        role=role,
    )


@tool
async def review(url: str, prompt: str) -> str:
    """分析图片内容：按 prompt 要求查看本地图片或 HTTP/HTTPS 地址并返回结果。

    可用于读取图片中的文字、表格、数值与结构，描述画面内容，或检查可见问题；
    可按需多次调用或并行分析多张图片，单轮运行内所有角色合计最多同时 5 个 review，
    并发闸门只排队等待，不设置总次数限制。消息中仅提供图片路径与指引时，需通过本工具获取图片内容。
    文档交付前的视觉缺陷检查应先完成文本、结构与几何校验，避免用视觉模型代替可判定的确定性检查。

    Args:
        url: 图片的本地路径（如 /attachments/a.png）或 HTTP/HTTPS 地址。
        prompt: 希望视觉模型回答的问题或分析要求。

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
        image_path: Path | None = None
        if not target.startswith(("http://", "https://")):
            # 本地路径可以是角色可见的虚拟路径，也可以是官方技能展开 $PWD 得到的授权工作区内绝对路径。
            image_path = _resolve_review_image(target, run_ctx)
        # 显式覆盖优先；留空按目录能力复用当前视觉模型或回退首个视觉模型。
        vision_model = runtime.resolve_review_model(run_ctx.cfg.agent.vision.model)
        # 运行级信号量覆盖真实文件读取与视觉模型请求；排队不失败，也不限制同一轮的总 review 次数。
        async with run_ctx.review_slots:
            if image_path is not None:
                data = await asyncio.to_thread(image_path.read_bytes)
                mime = mimetypes.guess_type(image_path.name)[0] or "image/png"
                target = f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"
            model = build_model(
                runtime, model=vision_model, streaming=False, reasoning="off", record_usage=False,
            )
            try:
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
            finally:
                # 视觉子调用独立借用一个客户端，失败或取消都不能遗留连接。
                await close_model_client(model)
    except (asyncio.CancelledError, *_TERMINAL_VISION_ERRORS):
        # 取消与已有终态异常原样向上传播，避免被工具错误包装成可无限重试的回执。
        raise
    except Exception as exc:
        # 参数、路径或模型调用失败以可恢复工具回执返回，由 Agent 决定是否修正后重试。
        raise ToolException(f"图片分析失败：{exc}") from exc
    return str(response.text).strip() or "视觉模型未返回内容"
