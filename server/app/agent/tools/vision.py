"""按全局配置分析图片，复用模型连接及视觉并发闸门。"""

from __future__ import annotations

import asyncio
import time
from functools import cache
from pathlib import Path
from uuid import uuid4

from deepagents.backends import CompositeBackend
from langchain_core.exceptions import ModelAPIError
from langchain_core.messages import HumanMessage
from langchain_core.tools import BaseTool, ToolException, tool
from loguru import logger

from app.agent.harness.context.images import (
    TURN_ATTACHMENT_STATE,
    encode_image,
    image_source,
    mark_current_attachment_accessed,
    resolve_attachment_cached,
)
from app.agent.harness.context.messages import extract_message_text
from app.agent.harness.metrics import emit_attachment_analysis, emit_usage_refresh
from app.agent.runtime.backend import resolve_target
from app.agent.runtime.contracts import AttachmentResolver
from app.agent.runtime.model import ReasoningChatOpenAI, build_vision_model
from app.core.config import settings
from app.core.logger import CURRENT_CALL_ID, error_reason, log_exception, redact_log


@cache
def get_vision_client() -> tuple[ReasoningChatOpenAI, asyncio.Semaphore]:
    """从全局配置延迟创建共享视觉模型和并发闸门，复用统一跨厂商协议适配层。"""
    cfg = settings.agent.vision
    model = build_vision_model(settings)
    if model is None or not cfg.enabled:
        # 注意这里抛 RuntimeError 而非 ToolException：视觉模型未配置属于部署问题，应暴露给部署方。
        raise RuntimeError("视觉模型未配置，请检查 config.yaml 中的 agent.vision")
    return model, asyncio.Semaphore(cfg.max_concurrency)


async def _match_sent_attachment(
    payload: str,
    path: Path,
    backend: CompositeBackend,
    resolve_attachment: AttachmentResolver | None,
) -> str | None:
    """将已解析的本地图片路径映射为当前会话已发送附件 ID；工作区生成图返回 None。"""
    if resolve_attachment is None:
        return None
    workspace_dir = resolve_target("/", backend).resolve()
    if path.is_relative_to(workspace_dir):
        # 优先用相对工作区的路径查会话附件；命中的才是用户发送的附件。
        relative = path.relative_to(workspace_dir).as_posix()
        if (matched := await resolve_attachment_cached(relative, resolve_attachment)) is not None:
            return matched
    # 再尝试用调用方传入的原始路径查询，兼容虚拟路径与直接给出的 attachment_id。
    return await resolve_attachment_cached(payload.lstrip("/"), resolve_attachment)


def build_review_tool(
    backend: CompositeBackend,
    *,
    agent_name: str = "tutor",
    resolve_attachment: AttachmentResolver | None = None,
) -> BaseTool:
    """将视觉工具绑定到当前角色的文件挂载，客户端和并发额度全局共享。"""

    @tool
    async def review(image_url: str, prompt: str) -> str:
        """分析图片、识别公式文字或审核图表/排版/关键帧；需要看图时调用本工具。

        Args:
            image_url: 当前角色可读取的图片虚拟路径，或 HTTP/HTTPS 图片地址。
            prompt: 需要视觉模型检查的具体内容与判定标准。

        Returns:
            视觉模型的检查结论。

        Raises:
            ToolException: 图片不可读取，或视觉服务调用失败。
        """
        attachment_id: str | None = None
        try:
            payload = image_source(image_url)
            if not payload.startswith(("http://", "https://")):
                # 本地图片先通过角色挂载表定位真实文件，再尝试关联到会话已发送附件。
                path = resolve_target(payload, backend)
                attachment_id = await _match_sent_attachment(payload, path, backend, resolve_attachment)
                mime, encoded = await asyncio.to_thread(
                    encode_image, path, cache=TURN_ATTACHMENT_STATE.get(),
                )
                payload = f"data:{mime};base64,{encoded}"
        except (OSError, ValueError) as exc:
            # 路径越界、文件不存在或类型不支持都转成工具回执，让模型换图片或改用其他方式。
            raise ToolException(f"无法读取目标图片：{redact_log(str(exc))}") from exc

        result = await analyze_image(payload, prompt)
        # 只有已定位到本会话已发送附件且调用成功时才登记持久化分析分组。
        if attachment_id is not None:
            mark_current_attachment_accessed(agent_name, attachment_id)
            emit_attachment_analysis(
                attachment_ids=(attachment_id,),
                source="review",
                agent=agent_name,
                prompt=prompt,
                result_text=result,
                tool_call_id=CURRENT_CALL_ID.get(),
            )
        return result

    return review


async def analyze_image(payload: str, prompt: str) -> str:
    """发送已准备的图片，记录一次视觉请求及其实际用量。"""
    cfg = settings.agent.vision
    call_id = uuid4().hex
    started = time.monotonic()
    labels = {"call_id": call_id, "parent_call_id": CURRENT_CALL_ID.get()}
    call_log = logger.bind(agent="vision", **labels)
    call_log.info(
        "视觉请求开始 model={} thinking={} timeout={}s",
        cfg.model,
        "on" if cfg.enable_thinking else "off",
        cfg.timeout,
    )
    try:
        model, semaphore = get_vision_client()
        message = HumanMessage(content=[
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": payload}},
        ])
        # 并发闸门只包住真正的模型调用；排队等待不占用上游并发额度。
        async with semaphore:
            response = await model.ainvoke([message], config={"run_id": call_id})
        emit_usage_refresh(
            "vision",
            call_id=str(response.response_metadata.get("call_id") or call_id),
        )
        result = extract_message_text(response.content).strip()
        if not result:
            if response.response_metadata.get("finish_reason") == "length":
                raise ModelAPIError(
                    "视觉模型输出达到 ModelGate 模型规格的 max_output_tokens 上限且正文为空；"
                    "请确认已关闭 agent.vision.enable_thinking 或调整 ModelGate 的模型规格"
                )
            raise ModelAPIError("视觉模型未返回有效内容")
        call_log.info(
            "视觉请求完成 elapsed_ms={} output_chars={}",
            int((time.monotonic() - started) * 1000), len(result),
        )
    except Exception as exc:
        # 失败同样对应一次物理调用，按实际 call_id 通知运行层刷新 Run Usage。
        emit_usage_refresh(
            "vision",
            call_id=str(getattr(exc, "call_id", None) or call_id),
        )
        # 统一脱敏后只取首行原因，返回可恢复的工具错误回执，不中止整轮运行。
        log_exception(
            exc, "视觉请求失败 model={}；原因：{}", cfg.model, error_reason(exc),
            agent="vision", **labels,
        )
        reason = redact_log(str(exc)).strip().splitlines()
        raise ToolException(
            f"视觉模型暂时不可用（{type(exc).__name__}）：{reason[0][:200] if reason else '底层未提供详细消息'}。"
            "该图片未完成审核；已生成的产物不受影响，可稍后重试或改用其他检查方式。"
        ) from exc
    return result
