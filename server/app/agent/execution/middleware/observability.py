"""观察模型与工具调用并发布脱敏进度事件；不修改图状态、模型或工具返回值。"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import uuid4

from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import (
    ExtendedModelResponse,
    ModelRequest,
    ModelResponse,
    ToolCallRequest,
)
from langchain_core.messages import BaseMessage, ToolMessage, convert_to_messages
from langgraph.config import get_config, get_stream_writer
from langgraph.errors import GraphBubbleUp
from langgraph.types import Command
from loguru import logger

from app.agent.execution.contracts import ChatPrincipal
from app.core.logger import redact_log

_RAW_RESULT_LIMIT = 2000
_SOURCES_JSON_LIMIT = 8192


def _bounded_sources(artifact: Any) -> list[dict[str, Any]] | None:
    """仅接受显式 `sources` 制品，脱敏并限制来源条目的总 JSON 字节数。"""
    if not isinstance(artifact, dict):
        return None
    raw_sources = artifact.get("sources")
    if not isinstance(raw_sources, list) or not all(isinstance(item, dict) for item in raw_sources):
        return None
    sources: list[dict[str, Any]] = []
    used = 0
    for item in raw_sources:
        cleaned = {
            str(key): redact_log(value) if isinstance(value, str) else value
            for key, value in item.items()
        }
        encoded = json.dumps(cleaned, ensure_ascii=False, default=str)
        size = len(encoded.encode("utf-8"))
        if used + size > _SOURCES_JSON_LIMIT:
            break
        sources.append(cleaned)
        used += size
    return sources


def _command_messages(result: ToolMessage | Command) -> list[BaseMessage]:
    """从普通工具回执或 LangGraph Command.update 中取出用于观测的消息列表。"""
    if isinstance(result, ToolMessage):
        return [result]
    updates = dict(result.update or ())
    if "messages" not in updates:
        return []
    value = updates["messages"]
    return convert_to_messages([value] if isinstance(value, (BaseMessage, dict)) else value)


def _tool_result(
    result: ToolMessage | Command,
) -> tuple[str, list[dict[str, Any]] | None, int | None]:
    """提取脱敏且有界的工具文本、显式来源与退出码，供进度事件直接发送。"""
    messages = _command_messages(result)
    if not messages:
        return "", None, None
    parts = [str(message.text) for message in messages]
    text = redact_log("\n".join(part for part in parts if part))
    if len(text) > _RAW_RESULT_LIMIT:
        text = text[:_RAW_RESULT_LIMIT]
    artifact = messages[-1].artifact if len(messages) == 1 else None
    exit_code = artifact.get("exit_code") if isinstance(artifact, dict) else None
    if not isinstance(exit_code, int) or isinstance(exit_code, bool):
        exit_code = None
    return text, _bounded_sources(artifact), exit_code


class ObservabilityMiddleware(AgentMiddleware):
    """观察模型与工具调用并发布进度事件与脱敏日志，不改变调用结果。"""

    def __init__(self, role: str, *, principal: ChatPrincipal | None = None) -> None:
        self.role = role
        self.principal = principal

    def _log(self, phase: str, name: str, call_id: str, state: str, elapsed_ms: int) -> None:
        logger.bind(
            agent=self.role,
            phase=phase,
            call_id=call_id,
            user_id=self.principal.user_id if self.principal is not None else None,
            conversation_id=self.principal.conversation_id if self.principal is not None else None,
        ).debug("{} {} state={} elapsed_ms={}", phase, name, state, elapsed_ms)

    def _emit(
        self,
        *,
        phase: str,
        name: str,
        call_id: str,
        state: str,
        elapsed_ms: int,
        result: str | None = None,
        sources: list[dict[str, Any]] | None = None,
        exit_code: int | None = None,
    ) -> None:
        try:
            metadata = get_config().get("metadata", {})
        except (KeyError, RuntimeError):
            metadata = {}
        event: dict[str, Any] = {
            "type": "progress",
            "agent": self.role,
            "phase": phase,
            "name": name,
            "call_id": call_id,
            "parent_call_id": metadata.get("lc_subagent_tool_call_id"),
            "state": state,
            "elapsed_ms": elapsed_ms,
        }
        if result is not None:
            event["result"] = result
        if sources is not None:
            event["sources"] = sources
        if exit_code is not None:
            event["exit_code"] = exit_code
        # 独立执行或单测没有 LangGraph 流上下文，事件静默忽略，不影响调用结果。
        try:
            writer = get_stream_writer()
        except (KeyError, RuntimeError):
            writer = None
        if writer is not None:
            writer(event)
        self._log(phase, name, call_id, state, elapsed_ms)

    async def _observe_call(
        self,
        *,
        phase: str,
        name: str,
        call_id: str,
        call: Callable[[], Awaitable[Any]],
    ) -> tuple[Any, int]:
        """执行一次模型或工具调用，统一发送开始与异常事件并返回结果和耗时。"""
        started = time.monotonic()
        self._emit(phase=phase, name=name, call_id=call_id, state="running", elapsed_ms=0)
        try:
            result = await call()
        except asyncio.CancelledError:
            self._emit(
                phase=phase, name=name, call_id=call_id, state="cancelled",
                elapsed_ms=int((time.monotonic() - started) * 1000),
            )
            raise
        except GraphBubbleUp:
            raise
        except Exception:
            self._emit(
                phase=phase, name=name, call_id=call_id, state="failed",
                elapsed_ms=int((time.monotonic() - started) * 1000),
            )
            raise
        return result, int((time.monotonic() - started) * 1000)

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse | ExtendedModelResponse]],
    ) -> ModelResponse | ExtendedModelResponse:
        """记录一次模型调用耗时与起止事件，不接触请求内容或响应状态。"""
        call_id = uuid4().hex
        response, elapsed_ms = await self._observe_call(
            phase="model",
            name="model",
            call_id=call_id,
            call=lambda: handler(request),
        )
        self._emit(
            phase="model", name="model", call_id=call_id, state="completed",
            elapsed_ms=elapsed_ms,
        )
        return response

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
    ) -> ToolMessage | Command:
        """记录工具调用起止、脱敏结果与来源，不改变返回值。"""
        call = request.tool_call
        name = str(call.get("name") or "tool")
        call_id = str(call.get("id") or uuid4().hex)
        result, elapsed_ms = await self._observe_call(
            phase="tool",
            name=name,
            call_id=call_id,
            call=lambda: handler(request),
        )
        result_text, sources, exit_code = _tool_result(result)
        state = (
            "failed"
            if isinstance(result, ToolMessage) and result.status == "error"
            else "completed"
        )
        self._emit(
            phase="tool", name=name, call_id=call_id, state=state,
            elapsed_ms=elapsed_ms,
            result="" if sources is not None else result_text,
            sources=sources,
            exit_code=exit_code,
        )
        return result
