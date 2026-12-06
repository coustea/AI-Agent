"""将 LangGraph 原生流转换为前端事件。"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import aclosing

from deepagents.middleware.summarization import SUMMARIZATION_EVENT_KEY, SummarizationEvent
from langchain.agents.middleware.model_call_limit import ModelCallLimitExceededError
from langchain_core.exceptions import (
    ContextOverflowError,
    ModelAPIError,
    ModelConnectionError,
    ModelRateLimitError,
    ModelTimeoutError,
)
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage, ToolMessage
from langgraph.errors import GraphRecursionError
from langgraph.graph.state import CompiledStateGraph

from app.agent.contracts import AgentEvent, ChatPrincipal, RunResult
from app.agent.messages import (
    ContextDataError,
    extract_message_text,
    extract_reasoning_text,
    validate_messages,
)
from app.agent.middleware.summary import effective_messages
from app.agent.tokens import estimate_context
from app.agent.model import ModelOutputTruncatedError, ModelProtocolError
from app.config import AppSettings
from app.logger import error_reason, redact_log


def _error_detail(exc: BaseException) -> str:
    """提取并脱敏底层异常原因，超长时截断保留头部关键信息。"""
    detail = redact_log(error_reason(exc))
    return detail if len(detail) <= 1200 else detail[:1200] + "…"


def format_run_error(exc: BaseException) -> tuple[str, bool]:
    """将底层异常转换为保留真实原因且已脱敏的用户提示及重试建议。"""
    if isinstance(exc, ContextDataError):
        return str(exc), False
    if isinstance(exc, ModelCallLimitExceededError):
        return (
            f"已达到本轮 {exc.run_limit} 次模型调用上限，已有文件保留在工作区，可发送新指令继续未完成的任务",
            False,
        )
    if isinstance(exc, GraphRecursionError):
        return "已达到本轮图执行步骤保护上限，已有文件保留在工作区", False
    if isinstance(exc, asyncio.CancelledError):
        return "生成已取消", False
    detail = _error_detail(exc)
    if isinstance(exc, ModelTimeoutError):
        return f"模型请求超时：{detail}", True
    if isinstance(exc, asyncio.TimeoutError):
        return f"操作等待超时：{detail}", True
    if isinstance(exc, ContextOverflowError):
        return f"当前输入超过模型上下文预算：{detail}", False
    if isinstance(exc, ModelOutputTruncatedError):
        return f"模型输出达到上限被截断：{detail}", True
    if isinstance(exc, ModelProtocolError):
        return f"模型返回的工具调用协议不完整：{detail}", True
    if isinstance(exc, ModelRateLimitError):
        return f"模型请求触发限流：{detail}", True
    if isinstance(exc, ModelConnectionError):
        return f"模型连接失败：{detail}", True
    if isinstance(exc, ModelAPIError):
        return f"模型接口报错：{detail}", True
    return f"生成失败：{detail}", False


def cached_tokens(usage: dict[str, object]) -> int:
    """读取供应商返回的提示缓存命中量。"""
    details = usage.get("input_token_details")
    if not isinstance(details, dict):
        return 0
    for key in ("cache_read", "cached_tokens", "cache_read_input_tokens"):
        value = details.get(key)
        if isinstance(value, int) and value > 0:
            return value
    return 0


async def stream_graph(
    graph: CompiledStateGraph,
    messages: list[BaseMessage],
    result: RunResult,
    *,
    principal: ChatPrincipal,
    cfg: AppSettings,
) -> AsyncIterator[AgentEvent]:
    """按单次调用的开始、失败与完成事件维护可提交的流式输出。

    Args:
        graph: 当前请求装配的 Agent 图。
        messages: 有效历史与本轮用户消息。
        result: 本轮执行结果和用量统计。
        principal: 当前会话的工作区身份。
        cfg: 本轮使用的运行配置。

    Yields:
        前端事件；失败调用的正文和思考立即撤回，取消时保留已展示内容。
    """
    execution = cfg.agent.execution
    context_window = cfg.agent.context.context_window
    config = {
        # LangGraph 统计的是节点跳转，不是模型调用；按调用上限和图节点数
        # 推导一个宽松的递归保护值，真正的模型调用上限由 ModelCallLimitMiddleware 执行。
        "recursion_limit": (execution.max_model_calls + 1) * len(graph.get_graph().nodes),
        "max_concurrency": execution.max_concurrency,
    }
    current_call: str | None = None
    streamed_thinking = False
    thinking_start: float | None = None
    active_tools: set[str] = set()
    seen_usage: set[str] = set()
    last_messages: list[BaseMessage] | None = None
    last_summary: SummarizationEvent | None = None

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
                    # Todo 等节点也会推送完整状态；只有历史或摘要变化才生成新快照。
                    if raw is last_messages and summary is last_summary:
                        continue
                    # 助手刚发出的工具调用尚未配对，等待工具结果归并后再生成快照。
                    if raw and isinstance(raw[-1], AIMessage) and raw[-1].tool_calls:
                        continue
                    effective = effective_messages(raw, summary)
                    try:
                        validate_messages(effective)
                    except ValueError:
                        continue
                    last_messages, last_summary = raw, summary
                    result.context_messages = effective
                    breakdown = estimate_context(effective)
                    result.context_breakdown = breakdown
                    result.context_tokens = sum(breakdown.values())
                    if effective and isinstance(effective[-1], AIMessage) and not effective[-1].tool_calls:
                        result.final_message = effective[-1]
                    if effective and isinstance(effective[-1], ToolMessage):
                        # 工具终态事件早于 Graph 状态归并；只保存已完整配对的新快照。
                        yield "checkpoint", {}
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
                        yield "thinking", {"text": reasoning, "call_id": current_call}
                    text = extract_message_text(chunk.content)
                    if text:
                        if thinking_start is not None:
                            result.thinking_ms += int((time.monotonic() - thinking_start) * 1000)
                            thinking_start = None
                        result.partial_text += text
                        yield "message", {"text": text, "call_id": current_call}
                    continue

                if mode != "custom" or not isinstance(payload, dict):
                    continue

                event_type = payload.get("type")
                if event_type == "model_response":
                    if not namespace and payload["call_id"] == current_call:
                        if payload["text"] != result.partial_text:
                            yield "message", {"text": payload["text"], "call_id": current_call, "reset": True}
                        if payload["reasoning"] and not streamed_thinking:
                            yield "thinking", {"text": payload["reasoning"], "call_id": current_call}
                    continue

                if event_type == "progress":
                    phase, state, call_id = (
                        payload.get("phase"), payload.get("state"), payload.get("call_id")
                    )

                    if phase == "tool" and isinstance(call_id, str):
                        if state == "running":
                            result.tool_calls.append(payload["name"])
                            active_tools.add(call_id)
                            result.peak_concurrency = max(result.peak_concurrency, len(active_tools))
                        else:
                            active_tools.discard(call_id)

                    if not namespace and payload.get("agent") == "tutor" and phase == "model":
                        if state == "running" and payload.get("elapsed_ms") == 0:
                            result.partial_text = ""
                            streamed_thinking = False
                            thinking_start = None
                            current_call = call_id

                        elif state == "failed" and call_id == current_call:
                            current_call = None
                            yield "message", {"text": "", "call_id": call_id, "reset": True}
                            yield "thinking", {"text": "", "call_id": call_id, "reset": True}
                            result.partial_text = ""
                            streamed_thinking = False
                            if thinking_start is not None:
                                result.thinking_ms += int((time.monotonic() - thinking_start) * 1000)
                                thinking_start = None

                        elif state == "completed" and call_id == current_call:
                            current_call = None
                            result.partial_text = ""

                    yield "progress", payload
                    continue

                if event_type == "context":
                    agent = str(payload.get("agent") or "unknown")
                    totals = result.model_usage.setdefault(agent, {})
                    totals["calls"] = totals.get("calls", 0) + 1
                    result.model_calls += 1
                    if not namespace and agent == "tutor":
                        result.request_tokens = payload["context_tokens"]
                        result.request_breakdown = payload["context_breakdown"]
                        yield "context", {**payload, "context_window": context_window}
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
                    totals = result.model_usage.setdefault(agent, {})
                    totals["usage_calls"] = totals.get("usage_calls", 0) + 1
                    for key in ("input_tokens", "output_tokens", "total_tokens"):
                        value = usage.get(key)
                        if value is not None:
                            totals[key] = totals.get(key, 0) + value
                            setattr(result, key, (getattr(result, key) or 0) + value)
                    cached = cached_tokens(usage)
                    if cached:
                        totals["cached_tokens"] = totals.get("cached_tokens", 0) + cached
                        result.cached_tokens += cached
                    yield "usage", {
                        **payload,
                        "cumulative_usage": {
                            key: getattr(result, key)
                            for key in ("input_tokens", "output_tokens", "total_tokens")
                        },
                    }
    finally:
        if thinking_start is not None:
            result.thinking_ms += int((time.monotonic() - thinking_start) * 1000)
