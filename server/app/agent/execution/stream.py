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
from app.agent.llm import extract_reasoning_text
from app.core.config import AppSettings
from app.storage.workspace import PublicPathFilter, PublicPathStream


def apply_message_event(
    segments: list[tuple[str | None, str]],
    data: dict[str, Any],
) -> None:
    """按 call_id 归并正文分片，供未完成运行保存半成品。"""
    raw_call_id = data.get("call_id")
    key = raw_call_id if isinstance(raw_call_id, str) else None
    text = str(data.get("text") or "")
    if not text:
        return
    if segments and segments[-1][0] == key:
        segments[-1] = (key, segments[-1][1] + text)
    else:
        segments.append((key, text))


def join_message_segments(segments: list[tuple[str | None, str]]) -> str:
    """把有效流式正文分片拼成可保存的半成品助手文本。"""
    return "\n\n".join(text for _, text in segments if text.strip())


_PERSISTED_UPDATE_NODES = frozenset({"model", "tools"})


class _StreamAccumulator:
    """独立解析根图节点更新，不依赖观测中间件或自定义持久化事件。

    create_agent 将模型调用与工具执行固定在根图 `model`、`tools` 节点。中间件钩子节点
    （如 PatchToolCallsMiddleware.before_agent 或摘要钩子）同样会更新图状态，但那些是
    单次调用的内存上下文变换，不应作为本轮新消息落库。因此这里只消费根图执行节点更新，
    并用消息 ID 排除对既有历史消息的改写回传。
    """

    def __init__(
        self,
        *,
        initial_messages: list[BaseMessage],
        paths: PublicPathFilter,
    ) -> None:
        self._known_ids: set[str] = {
            str(message_id)
            for message in initial_messages
            if (message_id := getattr(message, "id", None))
        }
        self.final_message: AIMessage | None = None
        self._paths = paths
        self._text_streams: dict[str, tuple[str, PublicPathStream]] = {}

    def _stream_text(self, channel: str, call_key: str, text: str) -> list[AgentOutput]:
        """把正文/思考分片送入路径脱敏流，跨分片的内部路径完整收敛后再下发。"""
        outputs: list[AgentOutput] = []
        active = self._text_streams.get(channel)
        if active is not None and active[0] != call_key:
            residual = active[1].finish()
            if residual:
                outputs.append(LiveEvent(channel, {"text": residual, "call_id": active[0]}))
            active = None
        if active is None:
            active = (call_key, PublicPathStream(self._paths))
            self._text_streams[channel] = active
        cleaned = active[1].feed(text)
        if cleaned:
            outputs.append(LiveEvent(channel, {"text": cleaned, "call_id": call_key}))
        return outputs

    def flush_text_streams(self) -> list[AgentOutput]:
        """结束当前模型输出时冲刷路径流中暂存的尾部，避免丢失末尾字符。"""
        outputs: list[AgentOutput] = []
        for channel, (call_key, stream) in list(self._text_streams.items()):
            residual = stream.finish()
            if residual:
                outputs.append(LiveEvent(channel, {"text": residual, "call_id": call_key}))
        self._text_streams.clear()
        return outputs

    def handle_updates(
        self,
        namespace: tuple[Any, ...],
        payload: dict[str, Any],
    ) -> list[AgentOutput]:
        """收集根图模型与工具节点新增消息，转为待落库的 AI 与工具回执。"""
        if namespace or not isinstance(payload, dict):
            return []
        # 模型节点完成时先冲刷流式文本尾部，再转发完整消息，保持事件顺序与内容一致。
        outputs: list[AgentOutput] = self.flush_text_streams()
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
                    outputs.append(PersistMessage(message))
                    if isinstance(message, AIMessage) and not message.tool_calls:
                        self.final_message = message
        return outputs

    def handle_message_chunk(
        self,
        namespace: tuple[Any, ...],
        payload: tuple[Any, dict[str, Any]],
    ) -> list[AgentOutput]:
        """直接按消息 ID 转发根模型的思考与正文分片，不依赖 progress 事件。"""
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
            out.extend(self._stream_text("thinking", call_key, reasoning))
        text = str(chunk.text)
        if text:
            out.extend(self._stream_text("message", call_key, text))
        return out

    def handle_custom(
        self,
        namespace: tuple[Any, ...],
        payload: Any,
    ) -> list[AgentOutput]:
        """转发观测层的进度事件与主 Agent 上下文水位事件。"""
        if not isinstance(payload, dict):
            return []
        event_type = payload.get("type")
        if event_type not in {"progress", "context"}:
            return []
        return [LiveEvent(str(event_type), dict(payload))]


async def stream_graph(
    graph: CompiledStateGraph[Any, Any],
    messages: list[BaseMessage],
    *,
    principal: ChatPrincipal,
    cfg: AppSettings,
) -> AsyncIterator[AgentOutput]:
    """无状态消费图流，唯一产出实时事件、完成消息与终态。"""
    execution = cfg.agent.execution
    config = {
        "recursion_limit": (execution.max_model_calls + 1) * len(graph.get_graph().nodes),
        "max_concurrency": execution.max_concurrency,
    }
    acc = _StreamAccumulator(
        initial_messages=messages,
        # 这里只过滤发给用户的事件文本；数据库仍保存原始执行上下文供后续轮次使用。
        paths=PublicPathFilter(
            workspace_dir=principal.workspace_dir,
            memory_dir=principal.memory_dir,
            skills_dir=cfg.skills_dir,
        ),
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

        for output in acc.flush_text_streams():
            yield output

        if acc.final_message is None or not str(acc.final_message.text).strip():
            logger.bind(phase="model").warning("Agent 运行结束但未返回有效正文")
            yield RunResult(STATUS_FAILED, "本轮未能生成有效回答，请重新生成", "empty_response")
            return
        yield RunResult(STATUS_COMPLETED)
    except GraphBubbleUp:
        raise
    except asyncio.CancelledError:
        for output in acc.flush_text_streams():
            yield output
        yield RunResult(STATUS_CANCELLED, "任务已停止", "cancelled")
