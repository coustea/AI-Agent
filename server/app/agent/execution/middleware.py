"""单主 Agent 统一执行中间件：运行上下文作用域、进度观测、Token 统计、并发写保护与截断拦截。"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable, Sequence
from typing import Any
from uuid import uuid4

from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import (
    ExtendedModelResponse,
    ModelRequest,
    ModelResponse,
    ToolCallRequest,
)
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage, convert_to_messages
from langgraph.config import get_stream_writer
from langgraph.errors import GraphBubbleUp
from langgraph.types import Command
from loguru import logger

from app.agent.execution.contracts import AgentRunContext, tool_scope
from app.agent.execution.errors import ContextCapacityError, OutputTruncatedError
from app.core.logger import redact_log

_RAW_RESULT_LIMIT = 2000
_SOURCES_JSON_LIMIT = 8192
_ARGS_JSON_LIMIT = 12288
_ARG_TEXT_LIMIT = 1500
_ARG_CODE_LIMIT = 4000
_FILE_MUTATION_TOOLS = frozenset({"write_file", "edit_file", "delete"})


def _clip_text(value: str, limit: int) -> tuple[str, bool]:
    """脱敏并按字符上限裁剪字符串，返回文本及是否截断。"""
    cleaned = redact_log(value)
    return (cleaned[:limit], True) if len(cleaned) > limit else (cleaned, False)


def _redact_and_clip(value: Any, *, max_str: int, depth: int = 0) -> Any:
    """递归脱敏并限制嵌套参数值大小，防止敏感信息或大载荷进入 SSE 事件。"""
    if isinstance(value, str):
        return _clip_text(value, max_str)[0]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if depth >= 4:
        return _clip_text(str(value), max_str)[0]
    if isinstance(value, dict):
        return {
            str(k): _redact_and_clip(v, max_str=max_str, depth=depth + 1)
            for k, v in list(value.items())[:30]
        }
    if isinstance(value, (list, tuple)):
        return [_redact_and_clip(item, max_str=max_str, depth=depth + 1) for item in list(value)[:30]]
    return _clip_text(str(value), max_str)[0]


def _clip_field(out: dict[str, Any], raw_args: dict[str, Any], key: str, limit: int) -> None:
    """将字符串参数脱敏裁剪后写入 out，超长时附带 `*_truncated` 标记。"""
    val = raw_args.get(key)
    if not isinstance(val, str):
        return
    cleaned = redact_log(val)
    out[key] = cleaned[:limit]
    if len(cleaned) > limit:
        out[f"{key}_truncated"] = True


def _bounded_args(name: str, raw_args: Any) -> dict[str, Any] | None:
    """按工具类型提取脱敏且有界的输入参数，供前端展示 Diff、终端卡与 Todo 进度。"""
    if not isinstance(raw_args, dict) or not raw_args:
        return None
    if name == "write_todos":
        raw_todos = raw_args.get("todos")
        if not isinstance(raw_todos, list):
            return None
        todos = [
            {
                "content": _clip_text(item["content"].strip(), 500)[0],
                **({"status": item["status"].strip()} if isinstance(item.get("status"), str) and item["status"].strip() else {}),
            }
            for item in raw_todos[:100]
            if isinstance(item, dict) and isinstance(item.get("content"), str) and item["content"].strip()
        ]
        return {"todos": todos}

    out: dict[str, Any] = {}
    if name in {"edit_file", "write_file"}:
        for key in ("file_path", "path"):
            if isinstance(val := raw_args.get(key), str):
                out[key] = _clip_text(val, 500)[0]
        if name == "edit_file":
            if isinstance(raw_args.get("replace_all"), bool):
                out["replace_all"] = raw_args["replace_all"]
            _clip_field(out, raw_args, "old_string", _ARG_CODE_LIMIT)
            _clip_field(out, raw_args, "new_string", _ARG_CODE_LIMIT)
        else:
            if isinstance(content := raw_args.get("content"), str):
                out["characters"] = len(content)
                out["bytes"] = len(content.encode("utf-8"))
            _clip_field(out, raw_args, "content", _ARG_CODE_LIMIT)
    elif name == "execute":
        _clip_field(out, raw_args, "command", _ARG_CODE_LIMIT)
        timeout = raw_args.get("timeout")
        if isinstance(timeout, (int, float)) and not isinstance(timeout, bool):
            out["timeout"] = timeout
    else:
        out = {str(k): _redact_and_clip(v, max_str=_ARG_TEXT_LIMIT) for k, v in raw_args.items()}

    if len(json.dumps(out, ensure_ascii=False, default=str).encode("utf-8")) <= _ARGS_JSON_LIMIT:
        return out or None
    trimmed: dict[str, Any] = {}
    used = 2
    for key, value in out.items():
        item_size = len(json.dumps({key: value}, ensure_ascii=False, default=str).encode("utf-8"))
        if used + item_size <= _ARGS_JSON_LIMIT:
            trimmed[key] = value
            used += item_size
        elif isinstance(value, str):
            trimmed[key] = value[: max(64, (_ARGS_JSON_LIMIT - used) // 2)]
            trimmed[f"{key}_truncated"] = True
            used = _ARGS_JSON_LIMIT
    return trimmed or None


def _bounded_sources(artifact: Any) -> list[dict[str, Any]] | None:
    """提取并脱敏显式 `sources` 制品，限制总 JSON 字节数。"""
    if not isinstance(artifact, dict):
        return None
    raw_sources = artifact.get("sources")
    if not isinstance(raw_sources, list) or not all(isinstance(item, dict) for item in raw_sources):
        return None
    sources: list[dict[str, Any]] = []
    used = 0
    for item in raw_sources:
        cleaned = {str(k): redact_log(v) if isinstance(v, str) else v for k, v in item.items()}
        size = len(json.dumps(cleaned, ensure_ascii=False, default=str).encode("utf-8"))
        if used + size > _SOURCES_JSON_LIMIT:
            break
        sources.append(cleaned)
        used += size
    return sources


def _tool_result(result: ToolMessage | Command) -> tuple[str, list[dict[str, Any]] | None, int | None]:
    """提取脱敏有界的工具文本、来源列表与退出码。"""
    if isinstance(result, ToolMessage):
        messages: list[BaseMessage] = [result]
    else:
        updates = dict(result.update or ())
        raw = updates.get("messages")
        messages = convert_to_messages([raw] if isinstance(raw, (BaseMessage, dict)) else raw) if raw else []
    if not messages:
        return "", None, None
    text = redact_log("\n".join(part for msg in messages if (part := str(msg.text))))[:_RAW_RESULT_LIMIT]
    artifact = messages[-1].artifact if len(messages) == 1 else None
    exit_code = artifact.get("exit_code") if isinstance(artifact, dict) else None
    if not isinstance(exit_code, int) or isinstance(exit_code, bool):
        exit_code = None
    return text, _bounded_sources(artifact), exit_code


def _parallel_mutation_conflict(request: ToolCallRequest) -> ToolMessage | None:
    """拦截同一模型响应中对同一文件路径发起的并发写/改/删调用。"""
    call = request.tool_call
    name = str(call.get("name") or "")
    if name not in _FILE_MUTATION_TOOLS:
        return None
    args = call.get("args") or {}
    target = str(args.get("file_path") or args.get("path") or "").strip().lstrip("./").lstrip("/")
    if not target:
        return None
    state_messages = (request.state or {}).get("messages") or []
    last_ai = next((m for m in reversed(state_messages) if isinstance(m, AIMessage)), None)
    if last_ai is None or len(last_ai.tool_calls) < 2:
        return None
    same_target = [
        tc for tc in last_ai.tool_calls
        if tc.get("name") in _FILE_MUTATION_TOOLS
        and str((tc.get("args") or {}).get("file_path") or (tc.get("args") or {}).get("path") or "").strip().lstrip("./").lstrip("/") == target
    ]
    if len(same_target) < 2:
        return None
    return ToolMessage(
        content=f"同一响应中对 '{target}' 发起了多次写/改/删操作，已拒绝并发修改；请合并为单次 write_file 或顺序执行。",
        tool_call_id=str(call.get("id") or ""),
        name=name,
        status="error",
    )


class RunExecutionMiddleware(AgentMiddleware):
    """统一管理单轮运行的工具作用域、实时进度事件、Token 统计、并发写保护与输出截断拦截。"""

    def __init__(
        self,
        run_ctx: AgentRunContext,
        *,
        breakdown: Sequence[dict[str, Any]] = (),
    ) -> None:
        """保存当前运行上下文与运行开始时一次性估算的输入构成。"""
        self._run_ctx = run_ctx
        self.principal = run_ctx.principal
        self._breakdown = [dict(item) for item in breakdown]
        self._overflow = False

    def _bound_logger(self, phase: str, call_id: str) -> Any:
        """返回绑定阶段、调用与会话标识的日志记录器。"""
        return logger.bind(
            phase=phase,
            call_id=call_id,
            user_id=self.principal.user_id,
            conversation_id=self.principal.conversation_id,
        )

    def _log(self, phase: str, name: str, call_id: str, state: str, elapsed_ms: int) -> None:
        """记录调用状态与耗时。"""
        level = "DEBUG" if state == "running" else "INFO"
        self._bound_logger(phase, call_id).log(level, "{} {} state={} elapsed_ms={}", phase, name, state, elapsed_ms)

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
        """向 LangGraph 自定义流推送脱敏进度事件。"""
        event: dict[str, Any] = {
            "type": "progress",
            "phase": phase,
            "name": name,
            "call_id": call_id,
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
        self._push_custom(event)
        self._log(phase, name, call_id, state, elapsed_ms)

    def _push_custom(self, event: dict[str, Any]) -> None:
        """向 LangGraph 自定义流推送结构化事件。"""
        try:
            writer = get_stream_writer()
        except (KeyError, RuntimeError):
            writer = None
        if writer is not None:
            writer(event)

    async def _observe_call(
        self,
        *,
        phase: str,
        name: str,
        call_id: str,
        call: Callable[[], Awaitable[Any]],
        args: dict[str, Any] | None = None,
    ) -> tuple[Any, int]:
        """包裹单次模型或工具调用，统一发送起止与异常状态事件。"""
        started = time.monotonic()
        self._emit(phase=phase, name=name, call_id=call_id, state="running", elapsed_ms=0, args=args)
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

    def _inspect_model_response(
        self,
        call_id: str,
        response: ModelResponse | ExtendedModelResponse,
        elapsed_ms: int,
    ) -> None:
        """记录标准 usage 与终止原因，并在 finish_reason=length 时阻断截断响应。"""
        model_response = response.model_response if isinstance(response, ExtendedModelResponse) else response
        usage: dict[str, Any] = {}
        finish_reason = ""
        truncated_ai: AIMessage | None = None
        for message in model_response.result:
            if not isinstance(message, AIMessage):
                continue
            if isinstance(message.usage_metadata, dict):
                usage = message.usage_metadata
            finish_reason = str(message.response_metadata.get("finish_reason") or "")
            if finish_reason == "length":
                truncated_ai = message

        details = usage.get("input_token_details")
        output_details = usage.get("output_token_details")
        cached = details.get("cache_read", 0) if isinstance(details, dict) else 0
        reasoning = output_details.get("reasoning", 0) if isinstance(output_details, dict) else 0
        model_log = self._bound_logger("model", call_id)
        model_log.info(
            "model usage elapsed_ms={} input_tokens={} output_tokens={} reasoning_tokens={} cached_tokens={} finish_reason={}",
            elapsed_ms,
            usage.get("input_tokens", 0),
            usage.get("output_tokens", 0),
            reasoning,
            cached,
            finish_reason or "-",
        )
        self._record_usage(usage)
        if truncated_ai is not None:
            model_log.warning(
                "模型输出达到最大长度被拦截 output_tokens={} has_tool_calls={}",
                usage.get("output_tokens", 0),
                bool(truncated_ai.tool_calls),
            )
            self._emit(phase="model", name="model", call_id=call_id, state="failed", elapsed_ms=elapsed_ms)
            raise OutputTruncatedError("模型输出达到最大长度，响应不完整")

    def _record_usage(self, usage: dict[str, Any]) -> None:
        """上报单次响应的标准 usage，并用实际占用更新上下文快照与超限标记。"""
        input_tokens = usage.get("input_tokens")
        if not isinstance(input_tokens, int) or isinstance(input_tokens, bool):
            return
        output_tokens = usage.get("output_tokens")
        output_value = output_tokens if isinstance(output_tokens, int) and not isinstance(output_tokens, bool) else 0
        input_details = usage.get("input_token_details")
        cached = input_details.get("cache_read", 0) if isinstance(input_details, dict) else 0
        output_details = usage.get("output_token_details")
        reasoning = output_details.get("reasoning", 0) if isinstance(output_details, dict) else 0
        self._push_custom({
            "type": "usage",
            "input_tokens": input_tokens,
            "output_tokens": output_value,
            "reasoning_tokens": reasoning if isinstance(reasoning, int) and not isinstance(reasoning, bool) else 0,
            "cached_tokens": cached if isinstance(cached, int) and not isinstance(cached, bool) else 0,
        })
        spec = self._run_ctx.model
        if spec is None:
            return
        overflow = (
            input_tokens > spec.input_budget
            or input_tokens + output_value > spec.context_window
        )
        self._overflow = overflow
        self._push_custom({
            "type": "context",
            "model": spec.id,
            "phase": "usage",
            "estimated": False,
            "input_tokens": input_tokens,
            "output_tokens": output_value,
            "input_budget": spec.input_budget,
            "context_window": spec.context_window,
            "overflow": overflow,
            "breakdown": self._breakdown,
        })

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse | ExtendedModelResponse]],
    ) -> ModelResponse | ExtendedModelResponse:
        """观测模型调用耗时、记录 usage 并拦截上下文超限或输出截断响应。"""
        if self._overflow:
            raise ContextCapacityError()
        call_id = uuid4().hex
        response, elapsed_ms = await self._observe_call(
            phase="model", name="model", call_id=call_id, call=lambda: handler(request),
        )
        self._inspect_model_response(call_id, response, elapsed_ms)
        self._emit(phase="model", name="model", call_id=call_id, state="completed", elapsed_ms=elapsed_ms)
        return response

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
    ) -> ToolMessage | Command:
        """绑定受信运行上下文、检测并发写冲突并发布工具进度事件。"""
        call = request.tool_call
        name = str(call.get("name") or "tool")
        call_id = str(call.get("id") or uuid4().hex)
        bounded_args = _bounded_args(name, call.get("args"))

        if conflict := _parallel_mutation_conflict(request):
            self._emit(
                phase="tool", name=name, call_id=call_id, state="failed",
                elapsed_ms=0, args=bounded_args, result=str(conflict.content),
            )
            return conflict

        async def _invoke() -> ToolMessage | Command:
            """在受信运行作用域内执行工具调用。"""
            with tool_scope(self._run_ctx):
                return await handler(request)

        result, elapsed_ms = await self._observe_call(
            phase="tool", name=name, call_id=call_id, call=_invoke, args=bounded_args,
        )
        result_text, sources, exit_code = _tool_result(result)
        state = "failed" if isinstance(result, ToolMessage) and result.status == "error" else "completed"
        self._emit(
            phase="tool", name=name, call_id=call_id, state=state, elapsed_ms=elapsed_ms,
            result="" if sources is not None else result_text,
            sources=sources,
            exit_code=exit_code,
        )
        return result
