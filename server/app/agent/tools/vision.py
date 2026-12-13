"""按全局配置分析图片，复用模型连接及视觉并发闸门。"""

from __future__ import annotations

import asyncio
import time
from functools import cache
from uuid import uuid4

from deepagents.backends import CompositeBackend
from langchain_core.exceptions import ModelAPIError
from langchain_core.messages import HumanMessage
from langchain_core.tools import BaseTool, ToolException, tool
from langchain_openai import ChatOpenAI
from loguru import logger

from app.agent.harness.context.images import (
    TURN_ATTACHMENT_STATE,
    encode_image,
    image_source,
    mark_current_attachment_accessed,
    resolve_attachment_cached,
)
from app.agent.harness.context.messages import extract_message_text
from app.agent.harness.context.tokens import estimate_context
from app.agent.harness.metrics import emit_attachment_analysis, emit_context_metrics, emit_usage_metrics
from app.agent.runtime.backend import resolve_target
from app.agent.runtime.contracts import AttachmentResolver
from app.core.config import settings
from app.core.logger import CURRENT_CALL_ID, error_reason, log_exception, redact_log


@cache
def get_vision_client() -> tuple[ChatOpenAI, asyncio.Semaphore]:
    """从全局配置延迟创建共享视觉模型和并发闸门，重试由 SDK 负责。"""
    cfg = settings.agent.vision
    if not (cfg.api_key and cfg.base_url and cfg.model):
        raise RuntimeError("视觉模型未配置，请检查 config.yaml 中的 agent.vision")
    model = ChatOpenAI(
        model=cfg.model,
        api_key=cfg.api_key,
        base_url=cfg.base_url.rstrip("/"),
        temperature=cfg.temperature,
        top_p=cfg.top_p,
        max_completion_tokens=cfg.max_tokens,
        timeout=cfg.timeout,
        max_retries=cfg.max_retries,
        seed=cfg.seed,
        reasoning_effort=cfg.reasoning_effort,
        use_responses_api=False,
    )
    return model, asyncio.Semaphore(cfg.max_concurrency)


async def _match_sent_attachment(
    payload: str,
    backend: CompositeBackend,
    resolve_attachment: AttachmentResolver | None,
) -> str | None:
    """将本地图片路径解析为当前会话已发送附件 ID；外部地址或工作区生成图返回 None。"""
    if resolve_attachment is None or payload.startswith(("http://", "https://")):
        return None
    path = resolve_target(payload, backend)
    workspace_dir = resolve_target("/", backend).resolve()
    if path.is_relative_to(workspace_dir):
        relative = path.relative_to(workspace_dir).as_posix()
        if (matched := await resolve_attachment_cached(relative, resolve_attachment)) is not None:
            return matched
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
                path = resolve_target(payload, backend)
                attachment_id = await _match_sent_attachment(payload, backend, resolve_attachment)
                mime, encoded = await asyncio.to_thread(
                    encode_image, path, cache=TURN_ATTACHMENT_STATE.get(),
                )
                payload = f"data:{mime};base64,{encoded}"
        except (OSError, ValueError) as exc:
            raise ToolException(f"无法读取目标图片：{redact_log(str(exc))}") from exc

        result = await analyze_image(payload, prompt)
        # 只有已定位到本会话已发送附件且调用成功时才登记持久化分析分组。
        if attachment_id is not None:
            mark_current_attachment_accessed(agent_name, attachment_id)
            emit_attachment_analysis(
                attachment_ids=(attachment_id,),
                source="review",
                agent=agent_name,
                scope="single",
                prompt=prompt,
                result_text=result,
                tool_call_id=CURRENT_CALL_ID.get(),
            )
        return result

    return review


async def analyze_image(payload: str, prompt: str) -> str:
    """发送已准备的图片，记录一次视觉请求及其实际用量。"""
    cfg = settings.agent.vision
    call_id = uuid4()
    started = time.monotonic()
    labels = {"call_id": str(call_id), "parent_call_id": CURRENT_CALL_ID.get()}
    call_log = logger.bind(agent="vision", **labels)
    call_log.info("视觉请求开始 model={} timeout={}s", cfg.model, cfg.timeout)
    try:
        model, semaphore = get_vision_client()
        message = HumanMessage(content=[
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": payload}},
        ])
        async with semaphore:
            emit_context_metrics("vision", estimate_context([message]), details={}, **labels)
            response = await model.ainvoke([message], config={"run_id": call_id})
        emit_usage_metrics("vision", response.usage_metadata, **labels)
        result = extract_message_text(response.content).strip()
        if not result:
            raise ModelAPIError("视觉模型未返回有效内容")
        call_log.info(
            "视觉请求完成 elapsed_ms={} output_chars={}",
            int((time.monotonic() - started) * 1000), len(result),
        )
    except Exception as exc:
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
