"""上报网关上下文计量快照与模型调用结束通知，不参与消息准备，也不解析或本地累计 Usage。"""

from typing import Any

from langgraph.config import get_config, get_stream_writer
from loguru import logger

from app.agent.runtime.model_gate import ContextTokenCount
from app.core.logger import CURRENT_CALL_ID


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
    counts: ContextTokenCount,
    *,
    call_id: str,
    parent_call_id: str | None = None,
    details: dict[str, int],
    attempt: int | None = None,
) -> None:
    """只上报已定稿的网关上下文计量快照（非调用 Usage），禁止观测层重新计算消息。"""
    logger.bind(agent=agent_name, call_id=call_id, parent_call_id=parent_call_id).debug(
        "网关上下文计量快照 tokens={} breakdown={} subsets={}",
        counts.total,
        counts.breakdown,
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
        "estimated": counts.estimated,
        "context_tokens": counts.total,
        "context_breakdown": counts.breakdown,
    }
    if details:
        # 附件文本是子项，已包含在所属消息分类中，不重复计入总量。
        payload["context_subsets"] = details
    publish_event(payload)


def emit_usage_refresh(agent_name: str, *, call_id: str) -> None:
    """通知运行层某次物理模型调用已结束，由服务层向 ModelGate 刷新该 Run 的权威 Usage。"""
    if not call_id:
        # 没有物理调用标识就无法与网关记录关联，宁可不通知也不推送无法归属的事件。
        return
    logger.bind(
        agent=agent_name, call_id=call_id, parent_call_id=CURRENT_CALL_ID.get(),
    ).debug("模型调用结束，触发 Run Usage 刷新")
    publish_event({
        "type": "usage",
        "agent": agent_name,
        "call_id": call_id,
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
