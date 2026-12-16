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
    effective_messages,
    extract_message_text,
    extract_reasoning_text,
    validate_messages,
)
from app.agent.harness.metrics import extract_cached_tokens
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
    # 缺失或非法 call_id 统一归为空键，与前端分片归并规则保持一致。
    key = raw_call_id if isinstance(raw_call_id, str) else None
    text = str(data.get("text") or "")
    if data.get("reset"):
        # 重试开始时清除同一调用的旧分片，再用新文本初始化。
        segments[:] = [item for item in segments if item[0] != key]
        if text:
            segments.append((key, text))
        return
    if not text:
        return
    # 同一调用的连续分片就地拼接；切换调用则新起段落，最终以空行连接。
    if segments and segments[-1][0] == key:
        segments[-1] = (key, segments[-1][1] + text)
    else:
        segments.append((key, text))


def join_message_segments(segments: list[tuple[str | None, str]]) -> str:
    """将有效流式正文分片按序拼接为可落库的助手回答文本。"""
    return "\n\n".join(text for _, text in segments if text.strip())


class _StreamAccumulator:
    """维护单轮图执行期间的正文缓冲、思考计时、用量账本、检查点与附件分析状态机。"""

    def __init__(
        self,
        *,
        context_window: int,
        enable_checkpoint: bool,
        root_agent: str,
        image_history_keep: int = 0,
    ) -> None:
        """初始化本轮流归并状态。"""
        self.context_window = context_window
        self.enable_checkpoint = enable_checkpoint
        self.root_agent = root_agent
        self.image_history_keep = image_history_keep

        # 流式正文与标签过滤状态：按 call_id 归并分片，reset 时撤回重试产生的旧文本。
        self.current_call: str | None = None
        self.streamed_thinking = False
        self.thinking_start: float | None = None
        self.thinking_ms = 0
        self.call_text = ""
        self.emitted_segments: list[tuple[str | None, str]] = []
        self.pending_tag = ""
        self.suppressing_tag = False
        self.final_message: BaseMessage | None = None

        # 快照与检查点状态：values 事件按对象身份去重，工具批处理完成后构建一次快照。
        self._last_messages: list[BaseMessage] | None = None
        self._last_summary: SummarizationEvent | None = None
        self._last_effective: list[BaseMessage] | None = None
        self._last_snapshot: ContextSnapshot | None = None

        # 用量、并发峰值与附件分析归并账本。
        self.request_tokens = 0
        self.request_breakdown: dict[str, int] | None = None
        self.cumulative_usage: dict[str, int | None] = {
            "input_tokens": None,
            "output_tokens": None,
            "total_tokens": None,
        }
        self.total_cached_tokens = 0
        self.model_calls = 0
        self.model_usage: dict[str, dict[str, int]] = {}
        self.tool_calls: list[str] = []
        self.peak_concurrency = 0
        self.analyses: list[AttachmentAnalysisDraft] = []
        self._seen_analyses: set[tuple[Any, ...]] = set()
        self._active_tools: set[str] = set()
        self._seen_usage: set[str] = set()

    def _reset_call(
        self,
        *,
        next_call: str | None = None,
        reset_thinking: bool = False,
        clear_thinking_start: bool = False,
    ) -> None:
        """在单次主模型调用切换边界重置正文与标签过滤缓冲。"""
        self.current_call = next_call
        self.call_text = ""
        self.pending_tag = ""
        self.suppressing_tag = False
        if reset_thinking:
            self.streamed_thinking = False
        if clear_thinking_start:
            self.thinking_start = None

    def _flush_thinking(self) -> None:
        """累计尚未结束的思考耗时。"""
        if self.thinking_start is not None:
            self.thinking_ms += int((time.monotonic() - self.thinking_start) * 1000)
            self.thinking_start = None

    def _emit_message(self, data: dict[str, Any]) -> StreamEvent:
        """同步更新流内有效正文归并状态并构造前端正文事件。"""
        apply_message_event(self.emitted_segments, data)
        return StreamEvent("message", data)

    def _merge_analysis(self, payload: dict[str, Any]) -> None:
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
        # 视觉工具按调用 ID+附件集合去重；模型分析还需包含问题与结论文本，避免同附件不同结论被吞。
        dedup_key = (
            (source, agent, draft.tool_call_id, ids)
            if source == "review"
            else (source, agent, draft.tool_call_id, ids, prompt, draft.result_text)
        )
        if dedup_key in self._seen_analyses:
            return
        self._seen_analyses.add(dedup_key)
        self.analyses.append(draft)

    def handle_values(self, namespace: tuple[Any, ...], payload: dict[str, Any]) -> list[AgentOutput]:
        """处理根图 values 状态：去重校验后更新最终回答或产出工具检查点。"""
        if namespace:
            return []
        raw = payload.get("messages", [])
        summary = payload.get(SUMMARIZATION_EVENT_KEY)
        if raw is self._last_messages and summary is self._last_summary:
            return []
        # 带工具调用的 AIMessage 不是最终回答，等工具回填后再评估。
        if raw and isinstance(raw[-1], AIMessage) and raw[-1].tool_calls:
            return []
        effective = effective_messages(raw, summary)
        try:
            validate_messages(effective)
        except ValueError:
            # 中间态可能短暂出现未配对工具调用，等下一个 values 事件再判断。
            return []
        self._last_messages, self._last_summary = raw, summary
        self._last_effective = effective
        # 状态已更新，清空此前检查点缓存避免 CPython id 复用误用旧快照。
        self._last_snapshot = None
        if effective and isinstance(effective[-1], AIMessage) and not effective[-1].tool_calls:
            self.final_message = effective[-1]
        if self.enable_checkpoint and effective and isinstance(effective[-1], ToolMessage):
            snapshot = build_snapshot(effective, keep_images=self.image_history_keep)
            self._last_snapshot = snapshot
            return [RunCheckpoint(snapshot=snapshot)]
        return []

    def handle_message_chunk(
        self, namespace: tuple[Any, ...], payload: tuple[Any, dict[str, Any]],
    ) -> list[AgentOutput]:
        """处理根图主模型流式分片：推送思考、过滤尾注标签并实时输出正文。"""
        chunk, metadata = payload
        if (
            namespace
            or metadata.get("langgraph_node") != "model"
            or metadata.get("lc_source") == "summarization"
            or not isinstance(chunk, AIMessageChunk)
            or self.current_call is None
        ):
            return []
        out: list[AgentOutput] = []
        reasoning = extract_reasoning_text(chunk)
        if reasoning:
            self.streamed_thinking = True
            if self.thinking_start is None:
                self.thinking_start = time.monotonic()
            out.append(StreamEvent("thinking", {"text": reasoning, "call_id": self.current_call}))
        text = extract_message_text(chunk.content)
        if text and not self.suppressing_tag:
            self._flush_thinking()
            # 标签可能被拆到两个分片，先拼接暂存前缀再整体查找。
            combined = self.pending_tag + text
            self.pending_tag = ""
            tag_pos = combined.find(ANALYSIS_OPEN_TAG)
            if tag_pos >= 0:
                emit_part = combined[:tag_pos]
                self.suppressing_tag = True
            else:
                emit_part, self.pending_tag = _split_trailing_tag_prefix(combined)
            if emit_part:
                self.call_text += emit_part
                out.append(self._emit_message({"text": emit_part, "call_id": self.current_call}))
        return out

    def handle_custom(self, namespace: tuple[Any, ...], payload: Any) -> list[AgentOutput]:
        """分发自定义事件：附件分析、响应对账、进度状态机、上下文估值与用量统计。"""
        if not isinstance(payload, dict):
            return []
        event_type = payload.get("type")
        if event_type == "context_checkpoint" and not namespace:
            snapshot = build_snapshot(payload["messages"], keep_images=self.image_history_keep)
            self._last_effective = snapshot.messages
            self._last_snapshot = snapshot
            return [RunCheckpoint(snapshot=snapshot)] if self.enable_checkpoint else []
        if event_type == "attachment_analysis":
            self._merge_analysis(payload)
            return []
        if event_type == "model_response":
            return self._on_model_response(namespace, payload)
        if event_type == "progress":
            return self._on_progress(namespace, payload)
        if event_type == "context":
            return self._on_context(namespace, payload)
        if event_type == "usage":
            return self._on_usage(payload)
        return []

    def _on_model_response(self, namespace: tuple[Any, ...], payload: dict[str, Any]) -> list[AgentOutput]:
        """用校验剥离后的完整回答校正流式分片，必要时发送 reset 撤回旧文本。"""
        if namespace or payload["call_id"] != self.current_call:
            return []
        out: list[AgentOutput] = []
        final_text = payload["text"]
        if self.pending_tag and self.call_text + self.pending_tag == final_text:
            self.call_text += self.pending_tag
            out.append(self._emit_message({"text": self.pending_tag, "call_id": self.current_call}))
        elif final_text != self.call_text:
            self.call_text = final_text
            out.append(self._emit_message({
                "text": final_text, "call_id": self.current_call, "reset": True,
            }))
        self.pending_tag = ""
        self.suppressing_tag = False
        if payload["reasoning"] and not self.streamed_thinking:
            out.append(StreamEvent("thinking", {
                "text": payload["reasoning"], "call_id": self.current_call,
            }))
        return out

    def _on_progress(self, namespace: tuple[Any, ...], payload: dict[str, Any]) -> list[AgentOutput]:
        """维护工具并发峰值与根 Agent 模型调用边界状态机，并转发 progress 事件。"""
        phase, state, call_id = payload.get("phase"), payload.get("state"), payload.get("call_id")
        is_heartbeat = bool(payload.get("heartbeat"))
        if phase == "tool" and isinstance(call_id, str):
            if state == "running" and not is_heartbeat:
                self.tool_calls.append(payload["name"])
                self._active_tools.add(call_id)
                self.peak_concurrency = max(self.peak_concurrency, len(self._active_tools))
            elif state != "running":
                self._active_tools.discard(call_id)

        out: list[AgentOutput] = []
        if not namespace and payload.get("agent") == self.root_agent and phase == "model":
            if state == "running" and not is_heartbeat:
                self._reset_call(next_call=call_id, reset_thinking=True, clear_thinking_start=True)
            elif state == "failed" and call_id == self.current_call:
                self._reset_call(reset_thinking=True)
                out.append(self._emit_message({"text": "", "call_id": call_id, "reset": True}))
                out.append(StreamEvent("thinking", {"text": "", "call_id": call_id, "reset": True}))
                self._flush_thinking()
            elif state == "completed" and call_id == self.current_call:
                self._reset_call()

        out.append(StreamEvent("progress", payload))
        return out

    def _on_context(self, namespace: tuple[Any, ...], payload: dict[str, Any]) -> list[AgentOutput]:
        """累加各智能体模型调用次数，并在根智能体时上报本轮上下文估值快照。"""
        agent = str(payload.get("agent") or "unknown")
        totals = self.model_usage.setdefault(agent, {})
        totals["calls"] = totals.get("calls", 0) + 1
        self.model_calls += 1
        if not namespace and agent == self.root_agent:
            self.request_tokens = payload["context_tokens"]
            self.request_breakdown = payload["context_breakdown"]
            return [StreamEvent("context", {**payload, "context_window": self.context_window})]
        return []

    def _on_usage(self, payload: dict[str, Any]) -> list[AgentOutput]:
        """按 call_id 去重累加供应商真实 usage，缺失字段保持 None 以区分“零”与“未提供”。"""
        call_id = payload.get("call_id")
        if not isinstance(call_id, str) or call_id in self._seen_usage:
            return []
        self._seen_usage.add(call_id)
        agent = str(payload.get("agent") or "unknown")
        usage = payload.get("usage")
        if not isinstance(usage, dict):
            usage = {}
        totals = self.model_usage.setdefault(agent, {})
        totals["usage_calls"] = totals.get("usage_calls", 0) + 1
        for key in ("input_tokens", "output_tokens", "total_tokens"):
            value = usage.get(key)
            if value is not None:
                totals[key] = totals.get(key, 0) + value
                self.cumulative_usage[key] = (self.cumulative_usage[key] or 0) + value
        cached = extract_cached_tokens(usage)
        if cached:
            totals["cached_tokens"] = totals.get("cached_tokens", 0) + cached
            self.total_cached_tokens += cached
        return [StreamEvent("usage", {**payload, "cumulative_usage": dict(self.cumulative_usage)})]

    def build_outcome(
        self,
        status: RunStatus,
        *,
        error: str = "",
        retryable: bool = False,
        exception: Exception | None = None,
    ) -> RunOutcome:
        """按实际可落库的稳定快照构造唯一运行终态，已建同状态快照直接复用不重复计数。"""
        self._flush_thinking()
        snapshot: ContextSnapshot | None = None
        if self._last_effective is not None:
            snapshot = (
                self._last_snapshot
                if self._last_snapshot is not None
                else build_snapshot(self._last_effective, keep_images=self.image_history_keep)
            )
        return RunOutcome(
            status=status,
            final_message=self.final_message if status == STATUS_COMPLETED else None,
            partial_text="" if status == STATUS_COMPLETED else join_message_segments(self.emitted_segments),
            error=error,
            retryable=retryable,
            exception=exception,
            snapshot=snapshot,
            request_tokens=self.request_tokens,
            request_breakdown=self.request_breakdown,
            input_tokens=self.cumulative_usage["input_tokens"],
            output_tokens=self.cumulative_usage["output_tokens"],
            total_tokens=self.cumulative_usage["total_tokens"],
            cached_tokens=self.total_cached_tokens,
            model_calls=self.model_calls,
            model_usage=self.model_usage,
            tool_calls=tuple(self.tool_calls),
            peak_concurrency=self.peak_concurrency,
            thinking_ms=self.thinking_ms,
            analyses=tuple(self.analyses),
        )


async def stream_graph(
    graph: CompiledStateGraph[Any, Any],
    messages: list[BaseMessage],
    *,
    principal: ChatPrincipal,
    cfg: AppSettings,
    enable_checkpoint: bool = True,
    root_agent: str = "tutor",
) -> AsyncIterator[AgentOutput]:
    """消费图流并返回唯一输出序列：StreamEvent、RunCheckpoint 与单次 RunOutcome。"""
    execution = cfg.agent.execution
    # 递归上限按“模型调用上限 × 图节点数”放大，给工具批处理与子图留出足够步骤。
    config = {
        "recursion_limit": (execution.max_model_calls + 1) * len(graph.get_graph().nodes),
        "max_concurrency": execution.max_concurrency,
    }
    acc = _StreamAccumulator(
        context_window=cfg.agent.context.context_window,
        enable_checkpoint=enable_checkpoint,
        root_agent=root_agent,
        image_history_keep=cfg.agent.context.image_history_keep,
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
                    outputs = acc.handle_values(namespace, payload)
                elif mode == "messages":
                    outputs = acc.handle_message_chunk(namespace, payload)
                elif mode == "custom":
                    outputs = acc.handle_custom(namespace, payload)
                else:
                    continue
                for output in outputs:
                    yield output

        # 唯一终态契约：图正常结束后校验最终回答有效性，仅产出一次 RunOutcome 且不再重抛异常。
        if acc.final_message is None or not extract_message_text(acc.final_message.content).strip():
            empty_err = ValueError("Agent 未返回有效的最终回答")
            err_msg, retryable = format_run_error(empty_err)
            yield acc.build_outcome(STATUS_FAILED, error=err_msg, retryable=retryable, exception=empty_err)
            return
        yield acc.build_outcome(STATUS_COMPLETED)
    except asyncio.CancelledError:
        yield acc.build_outcome(STATUS_CANCELLED, error="任务已停止")
    except Exception as exc:
        err_msg, retryable = format_run_error(exc)
        yield acc.build_outcome(STATUS_FAILED, error=err_msg, retryable=retryable, exception=exc)
