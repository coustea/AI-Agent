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
from app.storage.workspace import PublicPathFilter

_RAW_RESULT_LIMIT = 2000
_SOURCES_JSON_LIMIT = 8192
_ARGS_JSON_LIMIT = 12288
_ARG_TEXT_LIMIT = 1500
_ARG_CODE_LIMIT = 4000


def _clip_text(value: str, limit: int) -> tuple[str, bool]:
    """对字符串做日志脱敏并按字符上限裁剪，返回文本及是否发生截断。"""
    cleaned = redact_log(value)
    if len(cleaned) > limit:
        return cleaned[:limit], True
    return cleaned, False


def _redact_and_clip(value: Any, *, max_str: int, depth: int = 0) -> Any:
    """递归脱敏并限制嵌套参数值大小，防止大载荷或密钥进入 SSE 实时事件。"""
    if isinstance(value, str):
        clipped, _ = _clip_text(value, max_str)
        return clipped
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if depth >= 4:
        clipped, _ = _clip_text(str(value), max_str)
        return clipped
    if isinstance(value, dict):
        return {
            str(k): _redact_and_clip(v, max_str=max_str, depth=depth + 1)
            for k, v in list(value.items())[:30]
        }
    if isinstance(value, (list, tuple)):
        return [
            _redact_and_clip(item, max_str=max_str, depth=depth + 1)
            for item in list(value)[:30]
        ]
    clipped, _ = _clip_text(str(value), max_str)
    return clipped


def _bounded_args(name: str, raw_args: Any, paths: PublicPathFilter) -> dict[str, Any] | None:
    """按工具类型提取脱敏、去内部路径且有界的输入参数，供前端在 running 阶段实时展示。"""
    if not isinstance(raw_args, dict) or not raw_args:
        return None
    out: dict[str, Any] = {}
    if name == "write_todos":
        raw_todos = raw_args.get("todos")
        if isinstance(raw_todos, list):
            todos: list[dict[str, Any]] = []
            for item in raw_todos[:100]:
                if not isinstance(item, dict):
                    continue
                content = item.get("content")
                if not isinstance(content, str) or not content.strip():
                    continue
                cleaned_content, _ = _clip_text(content.strip(), 500)
                entry: dict[str, Any] = {"content": cleaned_content}
                status = item.get("status")
                if isinstance(status, str) and status.strip():
                    entry["status"] = status.strip()
                todos.append(entry)
            out["todos"] = todos
            return paths.tool_args(name, out)
    elif name == "edit_file":
        for key in ("file_path", "path"):
            val = raw_args.get(key)
            if isinstance(val, str):
                out[key], _ = _clip_text(val, 500)
        if "replace_all" in raw_args and isinstance(raw_args["replace_all"], bool):
            out["replace_all"] = raw_args["replace_all"]
        for key in ("old_string", "new_string"):
            val = raw_args.get(key)
            if isinstance(val, str):
                clipped, truncated = _clip_text(val, _ARG_CODE_LIMIT)
                out[key] = clipped
                if truncated:
                    out[f"{key}_truncated"] = True
    elif name == "write_file":
        for key in ("file_path", "path"):
            val = raw_args.get(key)
            if isinstance(val, str):
                out[key], _ = _clip_text(val, 500)
        content = raw_args.get("content")
        if isinstance(content, str):
            out["characters"] = len(content)
            out["bytes"] = len(content.encode("utf-8"))
            clipped, truncated = _clip_text(content, _ARG_CODE_LIMIT)
            out["content"] = clipped
            if truncated:
                out["content_truncated"] = True
        else:
            for stat_key in ("characters", "bytes"):
                val = raw_args.get(stat_key)
                if isinstance(val, int) and not isinstance(val, bool):
                    out[stat_key] = val
    elif name == "execute":
        command = raw_args.get("command")
        if isinstance(command, str):
            clipped, truncated = _clip_text(command, _ARG_CODE_LIMIT)
            out["command"] = clipped
            if truncated:
                out["command_truncated"] = True
        timeout = raw_args.get("timeout")
        if isinstance(timeout, (int, float)) and not isinstance(timeout, bool):
            out["timeout"] = timeout
    elif name == "task":
        subagent = raw_args.get("subagent_type")
        if isinstance(subagent, str):
            out["subagent_type"], _ = _clip_text(subagent, 120)
        desc = raw_args.get("description")
        if isinstance(desc, str):
            clipped, truncated = _clip_text(desc, 2000)
            out["description"] = clipped
            if truncated:
                out["description_truncated"] = True
    else:
        for key, value in raw_args.items():
            out[str(key)] = _redact_and_clip(value, max_str=_ARG_TEXT_LIMIT)

    # 在裁剪和 JSON 预算前统一去除内部路径，保证用户看到的参数不包含工作区/宿主目录。
    out = paths.tool_args(name, out)
    # 强制整体 JSON 字节预算上限，超出时从最长的字符串字段开始收缩或跳过。
    encoded_size = len(json.dumps(out, ensure_ascii=False, default=str).encode("utf-8"))
    if encoded_size > _ARGS_JSON_LIMIT:
        trimmed: dict[str, Any] = {}
        used = 2
        for key, value in out.items():
            item_json = json.dumps({key: value}, ensure_ascii=False, default=str)
            item_size = len(item_json.encode("utf-8"))
            if used + item_size <= _ARGS_JSON_LIMIT:
                trimmed[key] = value
                used += item_size
            elif isinstance(value, str):
                remaining = max(64, (_ARGS_JSON_LIMIT - used) // 2)
                trimmed[key] = value[:remaining]
                trimmed[f"{key}_truncated"] = True
                used = _ARGS_JSON_LIMIT
        return trimmed or None
    return out or None


def _bounded_sources(
    artifact: Any,
    paths: PublicPathFilter,
) -> list[dict[str, Any]] | None:
    """仅接受显式 `sources` 制品，脱敏、去内部路径并限制来源条目的总 JSON 字节数。"""
    if not isinstance(artifact, dict):
        return None
    raw_sources = artifact.get("sources")
    if not isinstance(raw_sources, list) or not all(isinstance(item, dict) for item in raw_sources):
        return None
    sources: list[dict[str, Any]] = []
    used = 0
    for item in raw_sources:
        cleaned = {
            str(key): paths.text(redact_log(value)) if isinstance(value, str) else value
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
    paths: PublicPathFilter,
) -> tuple[str, list[dict[str, Any]] | None, int | None]:
    """提取脱敏、去内部路径且有界的工具文本、显式来源与退出码，供进度事件直接发送。"""
    messages = _command_messages(result)
    if not messages:
        return "", None, None
    parts = [str(message.text) for message in messages]
    text = redact_log("\n".join(part for part in parts if part))
    text = paths.text(text)
    if len(text) > _RAW_RESULT_LIMIT:
        text = text[:_RAW_RESULT_LIMIT]
    artifact = messages[-1].artifact if len(messages) == 1 else None
    exit_code = artifact.get("exit_code") if isinstance(artifact, dict) else None
    if not isinstance(exit_code, int) or isinstance(exit_code, bool):
        exit_code = None
    return text, _bounded_sources(artifact, paths), exit_code


class ObservabilityMiddleware(AgentMiddleware):
    """观察模型与工具调用并发布进度事件与脱敏日志，不改变调用结果。"""

    def __init__(
        self,
        role: str,
        *,
        principal: ChatPrincipal | None = None,
        paths: PublicPathFilter | None = None,
    ) -> None:
        self.role = role
        self.principal = principal
        # 未传路径过滤器时仍会清理所有固定虚拟挂载路径，测试可独立验证脱敏行为。
        self._paths = paths or PublicPathFilter()

    def _log(self, phase: str, name: str, call_id: str, state: str, elapsed_ms: int) -> None:
        """输出调用状态与耗时；终态使用 INFO 便于排查慢调用，启动态保持 DEBUG 降噪。"""
        level = "DEBUG" if state == "running" else "INFO"
        logger.bind(
            agent=self.role,
            phase=phase,
            call_id=call_id,
            user_id=self.principal.user_id if self.principal is not None else None,
            conversation_id=self.principal.conversation_id if self.principal is not None else None,
        ).log(level, "{} {} state={} elapsed_ms={}", phase, name, state, elapsed_ms)

    def _emit(
        self,
        *,
        phase: str,
        name: str,
        call_id: str,
        state: str,
        elapsed_ms: int,
        args: dict[str, Any] | None = None,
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
        if args is not None:
            event["args"] = args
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
        args: dict[str, Any] | None = None,
    ) -> tuple[Any, int]:
        """执行一次模型或工具调用，统一发送开始与异常事件并返回结果和耗时。"""
        started = time.monotonic()
        self._emit(
            phase=phase, name=name, call_id=call_id, state="running",
            elapsed_ms=0, args=args,
        )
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
        bounded_args = _bounded_args(name, call.get("args"), self._paths)
        result, elapsed_ms = await self._observe_call(
            phase="tool",
            name=name,
            call_id=call_id,
            call=lambda: handler(request),
            args=bounded_args,
        )
        result_text, sources, exit_code = _tool_result(result, self._paths)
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
