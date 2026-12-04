"""按全局配置分析图片，复用模型连接及视觉并发闸门。"""

from __future__ import annotations

import asyncio
import time
from functools import cache
from uuid import uuid4

from langchain_openai import ChatOpenAI
from langchain_core.exceptions import ModelAPIError
from langchain_core.messages import HumanMessage
from langchain_core.tools import ToolException, tool
from loguru import logger

from app.chat.attachments.storage import load_image_data_url
from app.chat.messages import TURN_IMAGE_STATE, extract_message_text
from app.chat.middleware.tokens import AuxiliaryModelTokens
from app.chat.workspace import safe_join
from app.config import settings
from app.logger import CURRENT_CALL_ID, error_reason, log_exception, redact_log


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
        callbacks=[AuxiliaryModelTokens("vision")],
    )
    return model, asyncio.Semaphore(cfg.max_concurrency)


@tool
async def review(image_url: str, prompt: str) -> str:
    """分析图片、识别公式文字或审核图表/排版/关键帧；需要看图时调用本工具。

    Args:
        image_url: 工作区虚拟图片路径、HTTP/HTTPS 图片地址或 base64 data URL。
        prompt: 需要视觉模型检查的具体内容与判定标准。

    Returns:
        视觉模型的检查结论。

    Raises:
        ToolException: 图片不可读取，或视觉服务调用失败。
    """
    payload = image_url.strip()
    if not payload.startswith(("http://", "https://", "data:image/")):
        state = TURN_IMAGE_STATE.get()
        if state is None:
            raise ToolException("当前没有可用的会话工作区")
        try:
            path = safe_join(state.workspace_dir, payload.lstrip("/"))
            payload = await asyncio.to_thread(load_image_data_url, path, cache=state)
        except (OSError, ValueError) as exc:
            raise ToolException(f"无法读取目标图片：{redact_log(str(exc))}") from exc

    cfg = settings.agent.vision
    call_id = uuid4()
    started = time.monotonic()
    call_log = logger.bind(agent="vision", call_id=str(call_id), parent_call_id=CURRENT_CALL_ID.get())
    call_log.info("视觉请求开始 model={} timeout={}s", cfg.model, cfg.timeout)
    try:
        model, semaphore = get_vision_client()
        message = HumanMessage(content=[
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": payload}},
        ])
        async with semaphore:
            response = await model.ainvoke([message], config={"run_id": call_id})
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
            agent="vision", call_id=str(call_id), parent_call_id=CURRENT_CALL_ID.get(),
        )
        reason = redact_log(str(exc)).strip().splitlines()
        raise ToolException(
            f"视觉模型暂时不可用（{type(exc).__name__}）：{reason[0][:200] if reason else '底层未提供详细消息'}。"
            "该图片未完成审核；已生成的产物不受影响，可稍后重试或改用其他检查方式。"
        ) from exc
    return result
