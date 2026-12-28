"""将 LangGraph 原生流转为实时事件、已完成消息与唯一终态。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import aclosing
from typing import Any

from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage, ToolMessage
from langgraph.errors import GraphBubbleUp
from langgraph.graph.state import CompiledStateGraph
from loguru import logger

from app.agent.execution.contracts import (
    STATUS_CANCELLED,
    STATUS_COMPLETED,
    STATUS_FAILED,
    AgentOutput,
    ChatPrincipal,
    LiveEvent,
    PersistMessage,
    RunResult,
)
from app.agent.execution.errors import classify_run_error
from app.agent.llm import extract_reasoning_text
from app.chat_records import text_blocks
from app.core.config import AppSettings
from app.core.logger import error_reason, log_exception


_PERSISTED_UPDATE_NODES = frozenset({"model", "tools"})


class _StreamAccumulator:
    """独立解析根图节点更新，一次性产出事件、归一化消息、草稿正文与终态事实。"""

    def __init__(
        self,
        *,
        initial_messages: list[BaseMessage],
        model_name: str = "",
        input_budget: int = 0,
        context_window: int = 0,
    ) -> None:
        self._known_ids: set[str] = {
            str(message_id)
            for message in initial_messages
            if (message_id := getattr(message, "id", None))
        }
        self._draft: list[tuple[str | None, str]] = []
        self.final_message: AIMessage | None = None
        self._model_name = model_name
        self._input_budget = input_budget
        self._context_window = context_window

    def draft_text(self) -> str:
        """拼接尚未完成落库的流式正文草稿。"""
        return "\n\n".join(text for _, text in self._draft if text.strip())

    def _append_draft(self, call_id: str | None, text: str) -> None:
        """按 call_id 归并连续正文分片，供取消或失败时保留半成品。"""
        if self._draft and self._draft[-1][0] == call_id:
            self._draft[-1] = (call_id, self._draft[-1][1] + text)
        else:
            self._draft.append((call_id, text))

    def _persist(self, message: AIMessage | ToolMessage) -> PersistMessage:
        """把图内完成消息归一化为可落库字段，不暴露 LangChain 类型给服务层。"""
        if isinstance(message, AIMessage):
            self._draft.clear()
            return PersistMessage(
                role="assistant",
                content_blocks=text_blocks(str(message.text)),
                thinking=extract_reasoning_text(message).strip(),
                tool_calls=tuple(dict(call) for call in message.tool_calls),
                tool_call_id="",
                tool_name="",
            )
        return PersistMessage(
            role="tool",
            content_blocks=text_blocks(str(message.text)),
            thinking="",
            tool_calls=(),
            tool_call_id=message.tool_call_id,
            tool_name=message.name or "",
        )

    def handle_updates(
        self,
        namespace: tuple[Any, ...],
        payload: dict[str, Any],
    ) -> list[AgentOutput]:
        """收集根图模型与工具节点新增消息，转为待落库的 AI 与工具回执。"""
        if namespace or not isinstance(payload, dict):
            return []
        outputs: list[AgentOutput] = []
        for node_name, update in payload.items():
            if node_name not in _PERSISTED_UPDATE_NODES:
                continue
            # 模型包装中间件返回 Command 时，同一节点更新会以 dict 列表形式合并输出。
            entries = update if isinstance(update, list) else [update]
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                raw = entry.get("messages")
                if not isinstance(raw, list):
                    continue
                for message in raw:
                    if not isinstance(message, (AIMessage, ToolMessage)):
                        continue
                    message_id = getattr(message, "id", None)
                    key = str(message_id) if message_id else ""
                    if key:
                        if key in self._known_ids:
                            continue
                        self._known_ids.add(key)
                    if isinstance(message, AIMessage) and self._input_budget > 0:
                        tokens = _input_tokens(message)
                        if tokens is not None:
                            outputs.append(LiveEvent("context", {
                                "model": self._model_name,
                                "input_tokens": tokens,
                                "input_budget": self._input_budget,
                                "context_window": self._context_window,
                            }))
                    outputs.append(self._persist(message))
                    if isinstance(message, AIMessage) and not message.tool_calls:
                        self.final_message = message
        return outputs

    def handle_message_chunk(
        self,
        namespace: tuple[Any, ...],
        payload: tuple[Any, dict[str, Any]],
    ) -> list[AgentOutput]:
        """直接按消息 ID 转发根模型的思考与正文分片，并累积当前正文草稿。"""
        chunk, metadata = payload
        if (
            namespace
            or metadata.get("langgraph_node") != "model"
            or metadata.get("lc_source") == "summarization"
            or not isinstance(chunk, (AIMessageChunk, AIMessage))
        ):
            return []
        call_key = str(
            getattr(chunk, "id", None)
            or metadata.get("langgraph_step")
            or "model"
        )
        out: list[AgentOutput] = []
        reasoning = extract_reasoning_text(chunk)
        if reasoning:
            out.append(LiveEvent("thinking", {"text": reasoning, "call_id": call_key}))
        text = str(chunk.text)
        if text:
            self._append_draft(call_key, text)
            out.append(LiveEvent("message", {"text": text, "call_id": call_key}))
        return out

    def handle_custom(
        self,
        namespace: tuple[Any, ...],
        payload: Any,
    ) -> list[AgentOutput]:
        """原样转发中间件产出的运行轨迹事件，不解释或改写 payload。"""
        if not isinstance(payload, dict):
            return []
        event_type = payload.get("type")
        if not event_type:
            return []
        return [LiveEvent(str(event_type), dict(payload))]


def _input_tokens(message: AIMessage) -> int | None:
    """读取网关返回的标准 usage 输入 Token，仅用于展示，不在本地计算预算。"""
    usage = message.usage_metadata
    if not isinstance(usage, dict):
        return None
    value = usage.get("input_tokens")
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


async def stream_graph(
    graph: CompiledStateGraph[Any, Any],
    messages: list[BaseMessage],
    *,
    principal: ChatPrincipal,
    cfg: AppSettings,
    model_name: str = "",
    input_budget: int = 0,
    context_window: int = 0,
) -> AsyncIterator[AgentOutput]:
    """无状态消费图流，唯一产出实时事件、完成消息与终态。"""
    execution = cfg.agent.execution
    config = {
        "recursion_limit": (execution.max_model_calls + 1) * len(graph.get_graph().nodes),
        "max_concurrency": execution.max_concurrency,
    }
    acc = _StreamAccumulator(
        initial_messages=messages,
        model_name=model_name,
        input_budget=input_budget,
        context_window=context_window,
    )

    try:
        async with aclosing(graph.astream(
            {"messages": messages},
            config=config,
            context=principal,
            stream_mode=["messages", "custom", "updates"],
            subgraphs=True,
        )) as events:
            async for namespace, mode, payload in events:
                if mode == "updates":
                    outputs = acc.handle_updates(namespace, payload)
                elif mode == "messages":
                    outputs = acc.handle_message_chunk(namespace, payload)
                elif mode == "custom":
                    outputs = acc.handle_custom(namespace, payload)
                else:
                    continue
                for output in outputs:
                    yield output

        if acc.final_message is None or not str(acc.final_message.text).strip():
            logger.bind(phase="model").warning("Agent 运行结束但未返回有效正文")
            yield RunResult(
                STATUS_FAILED, "本轮未能生成有效回答，请重新生成", "empty_response",
                draft_text=acc.draft_text(),
            )
            return
        yield RunResult(STATUS_COMPLETED)
    except GraphBubbleUp:
        raise
    except asyncio.CancelledError:
        yield RunResult(
            STATUS_CANCELLED, "任务已停止", "cancelled",
            draft_text=acc.draft_text(),
        )
    except Exception as exc:
        category, user_error, is_operational = classify_run_error(exc)
        log_exception(
            exc,
            "Agent 执行终止 category={}；原因：{}",
            category,
            error_reason(exc),
            include_traceback=not is_operational,
            category=category,
        )
        yield RunResult(
            STATUS_FAILED, user_error, category,
            draft_text=acc.draft_text(),
        )
