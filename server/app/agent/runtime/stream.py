"""将 LangGraph 原生流归并为单一结构化输出流（事件、检查点与唯一终态）。"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import aclosing
from typing import Any

from deepagents.middleware.summarization import SUMMARIZATION_EVENT_KEY, SummarizationEvent
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage, ToolMessage
from langgraph.graph.state import CompiledStateGraph

from app.agent.harness.context.messages import (
    ANALYSIS_OPEN_TAG,
    build_snapshot,
    extract_message_text,
    extract_reasoning_text,
    validate_messages,
)
from app.agent.harness.middleware.summary import effective_messages
from app.agent.runtime.contracts import (
    STATUS_CANCELLED,
    STATUS_COMPLETED,
    STATUS_FAILED,
    AgentOutput,
    AnalysisScope,
    AnalysisSource,
    AttachmentAnalysisDraft,
    ChatPrincipal,
    ContextSnapshot,
    RunCheckpoint,
    RunOutcome,
    RunStatus,
    StreamEvent,
)
from app.agent.runtime.errors import format_run_error
from app.core.config import AppSettings


def cached_tokens(usage: dict[str, Any]) -> int:
    """读取供应商返回的提示缓存命中量。"""
    details = usage.get("input_token_details")
    if not isinstance(details, dict):
        return 0
    for key in ("cache_read", "cached_tokens", "cache_read_input_tokens"):
        value = details.get(key)
        if isinstance(value, int) and value > 0:
            return value
    return 0


def _merge_analysis(
    analyses: list[AttachmentAnalysisDraft],
    seen: set[tuple[Any, ...]],
    payload: dict[str, Any],
) -> None:
    """按分组归并本轮附件分析，保留同一回答内的多组独立分析并去除重复上报。"""
    raw_ids = payload.get("attachment_ids")
    if not isinstance(raw_ids, list):
        return
    ids = tuple(dict.fromkeys(aid for aid in raw_ids if isinstance(aid, str) and aid))
    raw_source = payload.get("source")
    if not ids or raw_source not in {"review", "model"}:
        return
    source: AnalysisSource = "review" if raw_source == "review" else "model"
    agent = str(payload.get("agent") or "tutor")
    scope: AnalysisScope = "multi" if len(ids) > 1 else "single"
    prompt = str(payload.get("prompt") or "")
    result_text = payload.get("result_text")
    tool_call_id = payload.get("tool_call_id")
    draft = AttachmentAnalysisDraft(
        attachment_ids=ids,
        source=source,
        agent=agent,
        scope=scope,
        prompt=prompt,
        result_text=str(result_text) if result_text is not None else None,
        tool_call_id=str(tool_call_id) if tool_call_id is not None else None,
    )
    dedup_key = (
        (source, agent, draft.tool_call_id, ids)
        if source == "review"
        else (source, agent, draft.tool_call_id, ids, prompt, draft.result_text)
    )
    if dedup_key in seen:
        return
    seen.add(dedup_key)
    analyses.append(draft)


def _split_trailing_tag_prefix(text: str) -> tuple[str, str]:
    """拆分末尾可能是结构化分析起始标签的前缀，其余正文立即流式发出。"""
    max_prefix = min(len(text), len(ANALYSIS_OPEN_TAG) - 1)
    for length in range(max_prefix, 0, -1):
        if text.endswith(ANALYSIS_OPEN_TAG[:length]):
            return text[:-length], text[-length:]
    return text, ""


def apply_message_event(
    segments: list[tuple[str | None, str]],
    data: dict[str, Any],
) -> None:
    """按与前端一致的 call_id 与 reset 语义归并流式正文分片，撤回重试失效的旧文本。"""
    raw_call_id = data.get("call_id")
    key = raw_call_id if isinstance(raw_call_id, str) else None
    text = str(data.get("text") or "")
    if data.get("reset"):
        segments[:] = [item for item in segments if item[0] != key]
        if text:
            segments.append((key, text))
        return
    if not text:
        return
    if segments and segments[-1][0] == key:
        segments[-1] = (key, segments[-1][1] + text)
    else:
        segments.append((key, text))


def join_message_segments(segments: list[tuple[str | None, str]]) -> str:
    """将有效流式正文分片按序拼接为可落库的助手回答文本。"""
    return "\n\n".join(text for _, text in segments if text.strip())


async def stream_graph(
    graph: CompiledStateGraph[Any, Any],
    messages: list[BaseMessage],
    *,
    principal: ChatPrincipal,
    cfg: AppSettings,
    checkpoint_interval: float | None = 0.0,
    root_agent: str = "tutor",
) -> AsyncIterator[AgentOutput]:
    """消费图流并返回唯一输出序列：StreamEvent、RunCheckpoint 与单次 RunOutcome。

    Args:
        graph: 当前请求装配的 Agent 图。
        messages: 有效历史与本轮用户消息。
        principal: 当前会话的工作区身份。
        cfg: 本轮使用的运行配置。
        checkpoint_interval: 检查点最小节流间隔（秒）；为 None 时禁用检查点构建（如重生成）。

    Yields:
        StreamEvent、RunCheckpoint，以及唯一一次作为流尾的 RunOutcome（不重复抛异常）。
    """
    execution = cfg.agent.execution
    context_window = cfg.agent.context.context_window
    config = {
        "recursion_limit": (execution.max_model_calls + 1) * len(graph.get_graph().nodes),
        "max_concurrency": execution.max_concurrency,
    }
    current_call: str | None = None
    streamed_thinking = False
    thinking_start: float | None = None
    thinking_ms = 0
    call_text = ""
    emitted_segments: list[tuple[str | None, str]] = []
    pending_tag = ""
    suppressing_tag = False
    final_message: BaseMessage | None = None
    last_effective: list[BaseMessage] | None = None
    last_checkpoint_at: float | None = None
    last_snapshot: ContextSnapshot | None = None
    request_tokens = 0
    request_breakdown: dict[str, int] | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    total_cached_tokens = 0
    model_calls = 0
    model_usage: dict[str, dict[str, int]] = {}
    tool_calls: list[str] = []
    peak_concurrency = 0
    analyses: list[AttachmentAnalysisDraft] = []
    seen_analyses: set[tuple[Any, ...]] = set()
    active_tools: set[str] = set()
    seen_usage: set[str] = set()
    last_messages: list[BaseMessage] | None = None
    last_summary: SummarizationEvent | None = None

    def flush_thinking() -> None:
        """累计尚未结束的思考耗时。"""
        nonlocal thinking_start, thinking_ms
        if thinking_start is not None:
            thinking_ms += int((time.monotonic() - thinking_start) * 1000)
            thinking_start = None

    def emit_message(data: dict[str, Any]) -> StreamEvent:
        """同步更新流内有效正文归并状态并构造前端正文事件。"""
        apply_message_event(emitted_segments, data)
        return StreamEvent("message", data)

    def build_outcome(
        status: RunStatus,
        *,
        error: str = "",
        retryable: bool = False,
        exception: Exception | None = None,
    ) -> RunOutcome:
        """按实际可落库的稳定快照构造唯一运行终态，已建同状态快照直接复用不重复计数。"""
        flush_thinking()
        snapshot: ContextSnapshot | None = None
        if last_effective is not None:
            snapshot = last_snapshot if last_snapshot is not None else build_snapshot(last_effective)
        return RunOutcome(
            status=status,
            final_message=final_message if status == STATUS_COMPLETED else None,
            partial_text="" if status == STATUS_COMPLETED else join_message_segments(emitted_segments),
            error=error,
            retryable=retryable,
            exception=exception,
            snapshot=snapshot,
            request_tokens=request_tokens,
            request_breakdown=request_breakdown,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=total_tokens,
            cached_tokens=total_cached_tokens,
            model_calls=model_calls,
            model_usage=model_usage,
            tool_calls=tuple(tool_calls),
            peak_concurrency=peak_concurrency,
            thinking_ms=thinking_ms,
            analyses=tuple(analyses),
        )

    try:
        async with aclosing(graph.astream(
            {"messages": messages},
            config=config,
            context=principal,
            stream_mode=["messages", "custom", "values"],
            subgraphs=True,
        )) as events:
            async for namespace, mode, payload in events:
                if mode == "values":
                    if namespace:
                        continue
                    raw = payload.get("messages", [])
                    summary = payload.get(SUMMARIZATION_EVENT_KEY)
                    if raw is last_messages and summary is last_summary:
                        continue
                    if raw and isinstance(raw[-1], AIMessage) and raw[-1].tool_calls:
                        continue
                    effective = effective_messages(raw, summary)
                    try:
                        validate_messages(effective)
                    except ValueError:
                        continue
                    last_messages, last_summary = raw, summary
                    last_effective = effective
                    # 状态已更新，清空此前检查点缓存避免 CPython id 复用误用旧快照。
                    last_snapshot = None
                    if effective and isinstance(effective[-1], AIMessage) and not effective[-1].tool_calls:
                        final_message = effective[-1]
                    if (
                        checkpoint_interval is not None
                        and effective
                        and isinstance(effective[-1], ToolMessage)
                    ):
                        now = time.monotonic()
                        # 先执行节流判断再调用 build_snapshot，避免为会被丢弃的检查点重复归一化与计数。
                        if last_checkpoint_at is None or now - last_checkpoint_at >= checkpoint_interval:
                            snapshot = build_snapshot(effective)
                            last_checkpoint_at = now
                            last_snapshot = snapshot
                            yield RunCheckpoint(snapshot=snapshot)
                    continue

                if mode == "messages":
                    chunk, metadata = payload
                    if (
                        namespace or metadata.get("langgraph_node") != "model"
                        or metadata.get("lc_source") == "summarization"
                        or not isinstance(chunk, AIMessageChunk) or current_call is None
                    ):
                        continue
                    reasoning = extract_reasoning_text(chunk)
                    if reasoning:
                        streamed_thinking = True
                        if thinking_start is None:
                            thinking_start = time.monotonic()
                        yield StreamEvent("thinking", {"text": reasoning, "call_id": current_call})
                    text = extract_message_text(chunk.content)
                    if text and not suppressing_tag:
                        flush_thinking()
                        combined = pending_tag + text
                        pending_tag = ""
                        tag_pos = combined.find(ANALYSIS_OPEN_TAG)
                        if tag_pos >= 0:
                            emit_part = combined[:tag_pos]
                            suppressing_tag = True
                        else:
                            emit_part, pending_tag = _split_trailing_tag_prefix(combined)
                        if emit_part:
                            call_text += emit_part
                            yield emit_message({"text": emit_part, "call_id": current_call})
                    continue

                if mode != "custom" or not isinstance(payload, dict):
                    continue

                event_type = payload.get("type")
                if event_type == "attachment_analysis":
                    _merge_analysis(analyses, seen_analyses, payload)
                    continue

                if event_type == "model_response":
                    if not namespace and payload["call_id"] == current_call:
                        final_text = payload["text"]
                        if pending_tag and call_text + pending_tag == final_text:
                            call_text += pending_tag
                            yield emit_message({"text": pending_tag, "call_id": current_call})
                        elif final_text != call_text:
                            call_text = final_text
                            yield emit_message({
                                "text": final_text, "call_id": current_call, "reset": True,
                            })
                        pending_tag = ""
                        suppressing_tag = False
                        if payload["reasoning"] and not streamed_thinking:
                            yield StreamEvent("thinking", {
                                "text": payload["reasoning"], "call_id": current_call,
                            })
                    continue

                if event_type == "progress":
                    phase, state, call_id = (
                        payload.get("phase"), payload.get("state"), payload.get("call_id")
                    )

                    if phase == "tool" and isinstance(call_id, str):
                        if state == "running":
                            tool_calls.append(payload["name"])
                            active_tools.add(call_id)
                            peak_concurrency = max(peak_concurrency, len(active_tools))
                        else:
                            active_tools.discard(call_id)

                    if not namespace and payload.get("agent") == root_agent and phase == "model":
                        if state == "running" and payload.get("elapsed_ms") == 0:
                            call_text = ""
                            pending_tag = ""
                            suppressing_tag = False
                            streamed_thinking = False
                            thinking_start = None
                            current_call = call_id

                        elif state == "failed" and call_id == current_call:
                            current_call = None
                            yield emit_message({"text": "", "call_id": call_id, "reset": True})
                            yield StreamEvent("thinking", {"text": "", "call_id": call_id, "reset": True})
                            call_text = ""
                            pending_tag = ""
                            suppressing_tag = False
                            streamed_thinking = False
                            flush_thinking()

                        elif state == "completed" and call_id == current_call:
                            current_call = None
                            call_text = ""
                            pending_tag = ""
                            suppressing_tag = False

                    yield StreamEvent("progress", payload)
                    continue

                if event_type == "context":
                    agent = str(payload.get("agent") or "unknown")
                    totals = model_usage.setdefault(agent, {})
                    totals["calls"] = totals.get("calls", 0) + 1
                    model_calls += 1
                    if not namespace and agent == root_agent:
                        request_tokens = payload["context_tokens"]
                        request_breakdown = payload["context_breakdown"]
                        yield StreamEvent("context", {**payload, "context_window": context_window})
                    continue

                if event_type == "usage":
                    call_id = payload.get("call_id")
                    if not isinstance(call_id, str) or call_id in seen_usage:
                        continue
                    seen_usage.add(call_id)
                    agent = str(payload.get("agent") or "unknown")
                    usage = payload.get("usage")
                    if not isinstance(usage, dict):
                        usage = {}
                    totals = model_usage.setdefault(agent, {})
                    totals["usage_calls"] = totals.get("usage_calls", 0) + 1
                    for key, value in (
                        ("input_tokens", usage.get("input_tokens")),
                        ("output_tokens", usage.get("output_tokens")),
                        ("total_tokens", usage.get("total_tokens")),
                    ):
                        if value is not None:
                            totals[key] = totals.get(key, 0) + value
                    if usage.get("input_tokens") is not None:
                        input_tokens = (input_tokens or 0) + usage["input_tokens"]
                    if usage.get("output_tokens") is not None:
                        output_tokens = (output_tokens or 0) + usage["output_tokens"]
                    if usage.get("total_tokens") is not None:
                        total_tokens = (total_tokens or 0) + usage["total_tokens"]
                    cached = cached_tokens(usage)
                    if cached:
                        totals["cached_tokens"] = totals.get("cached_tokens", 0) + cached
                        total_cached_tokens += cached
                    yield StreamEvent("usage", {
                        **payload,
                        "cumulative_usage": {
                            "input_tokens": input_tokens,
                            "output_tokens": output_tokens,
                            "total_tokens": total_tokens,
                        },
                    })

        # 唯一终态契约：图正常结束后校验最终回答有效性，仅产出一次 RunOutcome 且不再重抛异常。
        if final_message is None or not extract_message_text(final_message.content).strip():
            empty_err = ValueError("Agent 未返回有效的最终回答")
            err_msg, retryable = format_run_error(empty_err)
            yield build_outcome(STATUS_FAILED, error=err_msg, retryable=retryable, exception=empty_err)
            return
        yield build_outcome(STATUS_COMPLETED)
    except asyncio.CancelledError:
        yield build_outcome(STATUS_CANCELLED, error="任务已停止")
    except Exception as exc:
        err_msg, retryable = format_run_error(exc)
        yield build_outcome(STATUS_FAILED, error=err_msg, retryable=retryable, exception=exc)
