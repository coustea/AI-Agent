"""上报模型请求估值及供应商实际用量，不参与消息准备。"""

from contextvars import ContextVar
from typing import Any

from langgraph.config import get_config, get_stream_writer
from loguru import logger

FINAL_INPUT_ESTIMATE: ContextVar[tuple[dict[str, int], dict[str, int]] | None] = ContextVar("final_input_estimate", default=None)


def publish_event(event: dict[str, Any]) -> None:
    """在 LangGraph 流环境内发送自定义事件；独立执行或单测无流时静默忽略。"""
    try:
        writer = get_stream_writer()
    except (KeyError, RuntimeError):
        # 独立执行的 LangChain 工具有调用配置，但没有 LangGraph 事件流。
        return
    writer(event)


def emit_context_metrics(
    agent_name: str,
    breakdown: dict[str, int],
    *,
    call_id: str,
    parent_call_id: str | None = None,
    details: dict[str, int],
    attempt: int | None = None,
) -> None:
    """只上报已定稿的请求估值，禁止观测层重新计算消息。"""
    logger.bind(agent=agent_name, call_id=call_id, parent_call_id=parent_call_id).debug(
        "模型输入估算 tokens={} breakdown={} subsets={}",
        sum(breakdown.values()),
        breakdown,
        details,
    )
    metadata = get_config().get("metadata", {})
    payload: dict[str, Any] = {
        "type": "context",
        "agent": agent_name,
        "call_id": call_id,
        "parent_call_id": parent_call_id or metadata.get("lc_subagent_tool_call_id"),
        "attempt": attempt if attempt is not None else metadata.get("model_attempt"),
        "estimated": True,
        "context_tokens": sum(breakdown.values()),
        "context_breakdown": breakdown,
    }
    if details:
        # 附件文本是子项，已包含在所属消息分类中，不重复计入总量。
        payload["context_subsets"] = details
    publish_event(payload)


def emit_usage_metrics(
    agent_name: str,
    usage: dict[str, Any] | None,
    *,
    call_id: str,
    parent_call_id: str | None = None,
) -> None:
    """原样上报供应商真实 usage；没有 usage 时不伪造实际消耗。"""
    if usage is None:
        return
    logger.bind(agent=agent_name, call_id=call_id, parent_call_id=parent_call_id).info(
        "模型实际 usage input={} output={}",
        usage.get("input_tokens"),
        usage.get("output_tokens"),
    )
    publish_event({
        "type": "usage",
        "agent": agent_name,
        "call_id": call_id,
        "parent_call_id": parent_call_id,
        "usage": dict(usage),
    })


def emit_attachment_analysis(
    *,
    attachment_ids: tuple[str, ...] | list[str],
    source: str,
    agent: str,
    scope: str = "single",
    prompt: str = "",
    result_text: str | None = None,
    tool_call_id: str | None = None,
) -> None:
    """通过 LangGraph 自定义流回传待落库的附件分析分组，由流归并层统一汇总。"""
    ids = tuple(dict.fromkeys(aid for aid in attachment_ids if isinstance(aid, str) and aid))
    if not ids:
        return
    publish_event({
        "type": "attachment_analysis",
        "attachment_ids": list(ids),
        "source": source,
        "agent": agent,
        "scope": "multi" if len(ids) > 1 else "single",
        "prompt": prompt,
        "result_text": result_text,
        "tool_call_id": tool_call_id,
    })


def emit_model_response(*, call_id: str, text: str, reasoning: str) -> None:
    """上报完整校验与标注剥离后的模型回答及思考文本，用于流式分片最终对账。"""
    publish_event({
        "type": "model_response",
        "call_id": call_id,
        "text": text,
        "reasoning": reasoning,
    })
