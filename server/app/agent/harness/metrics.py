"""上报模型请求估值及供应商实际用量，不参与消息准备。"""

from typing import Any

from langgraph.config import get_config, get_stream_writer
from loguru import logger

def extract_cached_tokens(usage: dict[str, Any] | None) -> int:
    """从各供应商不同命名的 input_token_details 字段中统一提取缓存命中 Token 数。"""
    if not isinstance(usage, dict):
        return 0
    details = usage.get("input_token_details")
    if not isinstance(details, dict):
        return 0
    # 不同供应商缓存字段命名不一致，按优先级取第一个正整数值。
    for key in ("cache_read", "cached_tokens", "cache_read_input_tokens"):
        value = details.get(key)
        if isinstance(value, int) and value > 0:
            return value
    return 0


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
    # 事件字段与前端进度协议对齐：attempt 与 parent_call_id 优先取调用上下文。
    payload: dict[str, Any] = {
        "type": "context",
        "agent": agent_name,
        "call_id": call_id,
        "parent_call_id": parent_call_id or metadata.get("lc_subagent_tool_call_id"),
        "attempt": attempt,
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
        # 没有真实 usage 时不发送事件，流归并层据此保持累计值为“未提供”。
        return
    logger.bind(agent=agent_name, call_id=call_id, parent_call_id=parent_call_id).debug(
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
    prompt: str = "",
    result_text: str | None = None,
    tool_call_id: str | None = None,
) -> None:
    """通过 LangGraph 自定义流回传待落库的附件分析分组，由流归并层统一汇总。"""
    ids = tuple(dict.fromkeys(aid for aid in attachment_ids if isinstance(aid, str) and aid))
    if not ids:
        # 没有有效附件 ID 时不上报，避免产生空分析记录。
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
