"""将原生图流转换成前端事件，只缓存当前未完成的正文。"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import aclosing

from langchain.agents.middleware.model_call_limit import ModelCallLimitExceededError
from langchain_core.exceptions import (
    ContextOverflowError,
    ModelAPIError,
    ModelConnectionError,
    ModelRateLimitError,
    ModelTimeoutError,
)
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage
from langchain_openai import StreamChunkTimeoutError
from langgraph.errors import GraphRecursionError
from langgraph.graph.state import CompiledStateGraph

from app.chat.messages import (
    ContextDataError,
    extract_message_text,
    extract_reasoning_text,
    validate_messages,
)
from app.chat.middleware.summary import effective_messages
from app.chat.model import ModelOutputTruncatedError, ModelProtocolError
from app.chat.schemas import AgentEvent, RunResult
from app.chat.workspace import ChatPrincipal, ExecutionUnavailableError


def format_run_error(exc: BaseException) -> tuple[str, bool]:
    """将底层模型或网络异常转换为面向用户的脱敏中文提示及 `retryable` 重试建议标志。"""
    if isinstance(exc, ContextDataError):
        return str(exc), False
    if isinstance(exc, ModelCallLimitExceededError):
        return (
            f"已达到本轮 {exc.run_limit} 次模型调用上限，已有文件保留在工作区，可发送新指令继续未完成的任务",
            False,
        )
    if isinstance(exc, GraphRecursionError):
        return "已达到本轮图执行步骤保护上限，已有文件保留在工作区", False
    if isinstance(exc, ExecutionUnavailableError):
        return "执行环境不可用，请检查 Bash 和进程清理能力；已有文件保留在工作区", False
    if isinstance(exc, StreamChunkTimeoutError):
        if exc.chunks_received == 0:
            return "等待上游模型首个分片超时，已有文件保留，可重试继续任务", True
        return "上游模型长时间未返回新分片，已有文件保留，可重试继续任务", True
    if isinstance(exc, ModelTimeoutError):
        return "模型请求超时，已有文件保留，可重试继续任务", True
    if isinstance(exc, asyncio.TimeoutError):
        return "操作等待超时，已有文件保留，可重试继续任务", True
    if isinstance(exc, asyncio.CancelledError):
        return "生成已取消", False
    if isinstance(exc, ContextOverflowError):
        return "当前输入超过模型上下文预算，请减少本轮输入", False
    if isinstance(exc, ModelOutputTruncatedError):
        return "模型输出达到上限被截断，已有文件保留；请缩小本次输出范围后继续", True
    if isinstance(exc, ModelProtocolError):
        return "模型返回的工具调用协议不完整，已有文件保留，可重试继续任务", True
    if isinstance(exc, (ModelAPIError, ModelConnectionError, ModelRateLimitError)):
        return "上游模型服务暂时不可用，请重试", True
    return "生成失败，请稍后重试", False


def cached_tokens(usage: dict[str, object]) -> int:
    """读取供应商返回的提示缓存命中量，缺失时返回 0。

    Args:
        usage: 供应商原始 usage 字典。

    Returns:
        缓存命中的输入 Token 数。
    """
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
    max_steps: int,
    context_window: int,
    principal: ChatPrincipal,
    max_concurrency: int = 3,
) -> AsyncIterator[AgentEvent]:
    """转发调用观测，过滤子图与摘要正文，按显式调用边界处理未完成分片。

    Args:
        graph: 本轮独占的已编译图。
        messages: 从有效快照准备的输入。
        result: 捕获完整消息、有效输入及失败时的部分正文。
        max_steps: 当前 Agent 决策预算。
        context_window: 前端展示使用的模型窗口。
        principal: 传入框架运行上下文的会话身份与目录。
        max_concurrency: 当前图内并行任务上限。

    Yields:
        正文、思考、进度和上下文事件；终态由 Service 保存后发送。
    """
    current_call = None
    step = None
    streamed_thinking = False
    thinking_start: float | None = None
    config = {"recursion_limit": (max_steps + 1) * len(graph.get_graph().nodes),
              "max_concurrency": max_concurrency}
    seen_usage: set[str] = set()
    # 实际并发的工具调用集合：进度事件重复上报同一 call_id 时按幂等处理。
    active_tools: set[str] = set()
    try:
        async with aclosing(
            graph.astream(
                {"messages": messages},
                config=config,
                context=principal,
                stream_mode=["messages", "custom", "values"],
                subgraphs=True,
            )
        ) as stream:
            async for namespace, mode, payload in stream:
                if mode == "values":
                    if not namespace:
                        # 用官方摘要事件投影有效上下文，只保存配对完整的检查点。
                        effective = effective_messages(payload)
                        try:
                            validate_messages(effective)
                        except ValueError:
                            pass  # 工具节点尚未全部返回，继续使用上一份完整检查点。
                        else:
                            # 每次完整检查点都更新快照，摘要后产生的新消息同样进入持久化。
                            result.context_messages = effective
                            last = effective[-1] if effective else None
                            if isinstance(last, AIMessage) and not last.tool_calls:
                                result.final_message = last
                    continue
                if mode == "custom":
                    kind = payload.get("type")
                    if kind == "progress" and payload.get("phase") == "tool":
                        # 工具进度是并发是否真实的唯一实测来源：running 多次上报保持幂等。
                        if payload.get("state") == "running":
                            active_tools.add(payload["call_id"])
                            result.peak_concurrency = max(result.peak_concurrency, len(active_tools))
                        else:
                            active_tools.discard(payload["call_id"])
                    if kind == "context":
                        result.model_calls += 1
                        totals = result.model_usage.setdefault(payload["agent"], {})
                        totals["calls"] = totals.get("calls", 0) + 1
                    if kind == "usage":
                        call_id = payload["call_id"]
                        if call_id not in seen_usage:
                            seen_usage.add(call_id)
                            usage = payload["usage"]
                            agent = payload["agent"]
                            totals = result.model_usage.setdefault(agent, {})
                            totals["usage_calls"] = totals.get("usage_calls", 0) + 1
                            for key in ("input_tokens", "output_tokens", "total_tokens"):
                                if usage.get(key) is not None:
                                    totals[key] = totals.get(key, 0) + usage[key]
                                    setattr(result, key, (getattr(result, key) or 0) + usage[key])
                            cached = cached_tokens(usage)
                            if cached:
                                totals["cached_tokens"] = totals.get("cached_tokens", 0) + cached
                                result.cached_tokens += cached
                            yield "usage", {**payload, "cumulative_usage": {
                                key: getattr(result, key) for key in
                                ("input_tokens", "output_tokens", "total_tokens")}}
                        continue
                    if kind == "progress":
                        if (
                            not namespace
                            and payload["agent"] == "tutor"
                            and payload["phase"] == "model"
                        ):
                            if payload["state"] == "running" and payload["elapsed_ms"] == 0:
                                if step == payload["step"] and current_call is not None:
                                    yield (
                                        "message",
                                        {"text": "", "call_id": current_call, "reset": True},
                                    )
                                    yield (
                                        "thinking",
                                        {"text": "", "call_id": current_call, "reset": True},
                                    )
                                # 新调用或重试只保留本次分片，失败保存不能带上已撤回的正文。
                                result.partial_text = ""
                                streamed_thinking = False
                                thinking_start = None
                                step, current_call = payload["step"], payload["call_id"]
                            elif payload["state"] == "completed":
                                # 完整消息是权威内容，补齐非流式模型，并纠正分片与最终正文差异。
                                message = next(
                                    (
                                        m
                                        for m in reversed(result.transcript)
                                        if isinstance(m, AIMessage)
                                        and m.additional_kwargs.get("agent") == "tutor"
                                    ),
                                    None,
                                )
                                if message is not None:
                                    full = extract_message_text(message.content)
                                    if full != result.partial_text:
                                        yield (
                                            "message",
                                            {"text": full, "call_id": current_call, "reset": True},
                                        )
                                    reasoning = extract_reasoning_text(message)
                                    if reasoning and not streamed_thinking:
                                        yield (
                                            "thinking",
                                            {"text": reasoning, "call_id": current_call},
                                        )
                                result.partial_text = ""
                        if (
                            payload.get("state") == "completed"
                            and payload.get("phase") == "tool"
                            and result.context_messages is not None
                        ):
                            yield "checkpoint", {}
                        yield "progress", payload
                    elif kind == "context" and not namespace and payload["agent"] == "tutor":
                        for key in ("context_tokens", "context_breakdown"):
                            setattr(result, key, payload[key])
                        yield "context", {**payload, "context_window": context_window}
                    continue
                chunk, metadata = payload
                if (
                    namespace
                    or metadata.get("langgraph_node") != "model"
                    or metadata.get("lc_source") == "summarization"
                ):
                    continue
                if not isinstance(chunk, AIMessageChunk) or current_call is None:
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
    finally:
        if thinking_start is not None:
            result.thinking_ms += int((time.monotonic() - thinking_start) * 1000)
