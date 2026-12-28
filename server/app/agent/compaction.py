"""主 Agent（Tutor）上下文压缩模块：标准 usage 水位、清理/摘要、字符估算兜底与 SSE 事件。"""

from __future__ import annotations

import json
import math
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import uuid4

from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import (
    ExtendedModelResponse,
    ModelRequest,
    ModelResponse,
)
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    RemoveMessage,
    SystemMessage,
    ToolMessage,
)
from langgraph.config import get_stream_writer
from langgraph.graph.message import REMOVE_ALL_MESSAGES
from langgraph.types import Command
from loguru import logger

from app.agent.execution.errors import is_context_length_exceeded
from app.agent.llm import ModelGateError, ModelRuntime
from app.core.config import ContextSettings
from app.core.logger import error_reason

_CLEARED_TOOL_PLACEHOLDER = "[早先工具结果已清理]"
_ANCHOR_ARG_KEYS = frozenset({"file_path", "path", "command", "query", "url", "attachment_id"})
_ANCHOR_MAX_CHARS = 160
_ARG_MAX_CHARS = 120
_SUMMARY_MESSAGE_MAX_CHARS = 1500
_SUMMARY_SYSTEM_PROMPT = (
    "请将历史对话压缩为 4 段简洁中文摘要，保留关键事实与工具轨迹；不要编造信息，不要输出开场白：\n"
    "1. 目标与约束\n"
    "2. 已执行工具与产物（保留路径、命令或 URL）\n"
    "3. 关键结论与已确认决策\n"
    "4. 未完成事项与下一步"
)


def _compact_tool_args(args: dict[str, Any]) -> dict[str, Any]:
    """压缩旧工具调用参数：保留短锚点字段，长文本与嵌套参数折叠为省略说明。"""
    compacted: dict[str, Any] = {}
    for key, value in args.items():
        if key in _ANCHOR_ARG_KEYS:
            text = str(value)
            compacted[key] = text if len(text) <= _ANCHOR_MAX_CHARS else f"{text[:_ANCHOR_MAX_CHARS]}..."
        elif isinstance(value, str):
            compacted[key] = value if len(value) <= _ARG_MAX_CHARS else f"[已省略 {len(value)} 字]"
        elif isinstance(value, (dict, list, tuple)):
            text = str(value)
            compacted[key] = value if len(text) <= _ARG_MAX_CHARS else f"[已省略 {len(text)} 字符]"
        else:
            compacted[key] = value
    return compacted


def _clear_old_tools(messages: list[BaseMessage], keep: int) -> tuple[list[BaseMessage], bool]:
    """清理除最近 keep 条外的旧工具结果，并保留旧工具调用中的短锚点参数。"""
    tool_indices = [idx for idx, msg in enumerate(messages) if isinstance(msg, ToolMessage)]
    drop_count = max(0, len(tool_indices) - max(0, keep))
    if drop_count == 0:
        return messages, False
    drop_indices = set(tool_indices[:drop_count])
    drop_call_ids = {
        messages[idx].tool_call_id
        for idx in drop_indices
        if isinstance(messages[idx], ToolMessage) and messages[idx].tool_call_id
    }
    updated: list[BaseMessage] = []
    changed = False
    for idx, msg in enumerate(messages):
        if idx in drop_indices and isinstance(msg, ToolMessage):
            if msg.content != _CLEARED_TOOL_PLACEHOLDER:
                updated.append(msg.model_copy(update={"content": _CLEARED_TOOL_PLACEHOLDER}))
                changed = True
            else:
                updated.append(msg)
            continue
        if isinstance(msg, AIMessage) and msg.tool_calls and drop_call_ids:
            new_calls: list[Any] = []
            call_changed = False
            for call in msg.tool_calls:
                if not isinstance(call, dict):
                    new_calls.append(call)
                    continue
                if call.get("id") in drop_call_ids:
                    raw_args = call.get("args")
                    compacted_args = _compact_tool_args(raw_args if isinstance(raw_args, dict) else {})
                    if compacted_args != raw_args:
                        new_calls.append({**call, "args": compacted_args})
                        call_changed = True
                        continue
                new_calls.append(call)
            if call_changed:
                updated.append(msg.model_copy(update={"tool_calls": new_calls}))
                changed = True
            else:
                updated.append(msg)
            continue
        updated.append(msg)
    return updated, changed


def _safe_cutoff(messages: list[BaseMessage], keep_count: int) -> int:
    """定位不拆散 AI 工具调用与 ToolMessage 配对的历史切分点。"""
    if keep_count <= 0:
        return len(messages)
    if len(messages) <= keep_count:
        return 0
    cutoff = len(messages) - keep_count
    while cutoff > 0 and isinstance(messages[cutoff], ToolMessage):
        cutoff -= 1
    return cutoff if cutoff > 0 else 0


def _clip_summary_text(text: str) -> str:
    """截断摘要输入的单个文本片段，避免单条长输出挤占摘要预算。"""
    if len(text) <= _SUMMARY_MESSAGE_MAX_CHARS:
        return text
    return text[:_SUMMARY_MESSAGE_MAX_CHARS] + "..."


def _format_messages_for_summary(messages: list[BaseMessage]) -> str:
    """把待摘要历史转为纯文本，保留助手工具调用轨迹与短锚点参数。"""
    lines: list[str] = []
    for msg in messages:
        if isinstance(msg, HumanMessage):
            role = "摘要" if msg.additional_kwargs.get("lc_source") == "summarization" else "用户"
            text = _clip_summary_text(str(msg.text).strip())
            if text:
                lines.append(f"[{role}] {text}")
        elif isinstance(msg, AIMessage):
            if msg.tool_calls:
                rendered_calls: list[str] = []
                for call in msg.tool_calls:
                    name = str(call.get("name") or "tool") if isinstance(call, dict) else "tool"
                    raw_args = call.get("args") if isinstance(call, dict) else {}
                    args = _compact_tool_args(raw_args if isinstance(raw_args, dict) else {})
                    rendered_calls.append(
                        f"{name}({json.dumps(args, ensure_ascii=False, sort_keys=True, default=str)})"
                    )
                lines.append(f"[助手工具] {', '.join(rendered_calls)}")
            text = _clip_summary_text(str(msg.text).strip())
            if text:
                lines.append(f"[助手] {text}")
        elif isinstance(msg, ToolMessage):
            text = _clip_summary_text(str(msg.text).strip())
            if text:
                lines.append(f"[工具({msg.name or 'tool'})] {text}")
        else:
            text = _clip_summary_text(str(msg.text).strip())
            if text:
                lines.append(f"[{msg.type}] {text}")
    return "\n\n".join(lines)


def _response_usage_tokens(response: ModelResponse | ExtendedModelResponse) -> int | None:
    """读取标准 usage_metadata 中的输入 Token，作为上下文水位。"""
    model_resp = response.model_response if isinstance(response, ExtendedModelResponse) else response
    for msg in reversed(model_resp.result):
        if isinstance(msg, AIMessage) and isinstance(msg.usage_metadata, dict):
            tokens = msg.usage_metadata.get("input_tokens")
            if isinstance(tokens, int) and not isinstance(tokens, bool) and tokens >= 0:
                return tokens
    return None


def _estimate_input_tokens(request: ModelRequest) -> int:
    """无标准水位时按中文 1 字≈1 token、ASCII 4 字符≈1 token 估算本次输入。"""
    chunks: list[str] = []
    for message in request.messages:
        text = str(message.text)
        if text:
            chunks.append(text)
        if isinstance(message, AIMessage) and message.tool_calls:
            chunks.append(json.dumps(message.tool_calls, ensure_ascii=False, default=str))
    if request.system_message is not None:
        system_text = str(request.system_message.text)
        if system_text:
            chunks.append(system_text)
    for tool in request.tools:
        if isinstance(tool, dict):
            chunks.append(json.dumps(tool, ensure_ascii=False, default=str))
        else:
            for value in (
                getattr(tool, "name", ""),
                getattr(tool, "description", ""),
                json.dumps(getattr(tool, "args", {}), ensure_ascii=False, default=str),
            ):
                if value:
                    chunks.append(str(value))
    combined = "\n".join(chunks)
    ascii_chars = sum(1 for ch in combined if ch.isascii())
    non_ascii_chars = len(combined) - ascii_chars
    return math.ceil(ascii_chars / 4) + non_ascii_chars


class MainContextMiddleware(AgentMiddleware):
    """仅作用于主 Agent（Tutor）的标准 usage 水位压缩、字符估算兜底与 SSE 推送中间件。"""

    def __init__(self, runtime: ModelRuntime, cfg: ContextSettings) -> None:
        self.runtime = runtime
        self.cfg = cfg
        self._last_input_tokens: int | None = None
        self._summarize_cooldown = False

    def _capabilities(self, model: BaseChatModel) -> tuple[str, int, int]:
        """返回当前主模型 id、上下文窗口与输入预算；能力来自 ModelGate 目录快照。"""
        model_name = getattr(model, "model_name", None) or self.runtime.model
        try:
            capabilities = self.runtime.capabilities_for(model_name)
        except ModelGateError:
            capabilities = self.runtime.capabilities
        return (
            model_name,
            capabilities.context_window,
            capabilities.effective_input_budget,
        )

    def _emit_context(
        self,
        input_tokens: int,
        model_name: str,
        context_window: int,
        budget: int,
        *,
        compacted: bool = False,
    ) -> None:
        """向当前运行 SSE 流推送主 Agent 上下文占用快照，不推送字符估算值。"""
        try:
            writer = get_stream_writer()
        except (KeyError, RuntimeError):
            return
        writer({
            "type": "context",
            "model": model_name,
            "input_tokens": input_tokens,
            "input_budget": budget,
            "context_window": context_window,
            "exceeds": input_tokens > budget,
            "clear_tools_ratio": self.cfg.clear_tools_ratio,
            "summarize_ratio": self.cfg.summarize_ratio,
            "compacted": compacted,
        })

    async def _summarize(
        self, model: BaseChatModel, messages: list[BaseMessage],
    ) -> HumanMessage | None:
        """使用非流式模型副本将早先历史压缩为单条 4 段结构化中文摘要消息。"""
        transcript = _format_messages_for_summary(messages)
        if not transcript:
            return None
        summary_model = (
            model.model_copy(update={"streaming": False}) if hasattr(model, "streaming") else model
        )
        try:
            result = await summary_model.ainvoke([
                SystemMessage(content=_SUMMARY_SYSTEM_PROMPT),
                HumanMessage(content=transcript),
            ])
        except Exception as exc:
            logger.bind(phase="context").warning("历史摘要生成失败，跳过本轮压缩：{}", error_reason(exc))
            return None
        summary_text = str(result.text).strip()
        if not summary_text:
            return None
        return HumanMessage(
            id=str(uuid4()),
            content=f"[早先对话摘要]\n{summary_text}",
            additional_kwargs={"lc_source": "summarization"},
        )

    async def _compact(
        self,
        model: BaseChatModel,
        messages: list[BaseMessage],
        *,
        clear_tools: bool,
        summarize: bool,
    ) -> tuple[list[BaseMessage], bool, bool]:
        """按需先清理旧工具结果，再摘要早先历史；返回新消息、是否修改、是否摘要。"""
        modified = False
        summarized = False
        if clear_tools:
            cleared, did_clear = _clear_old_tools(messages, self.cfg.tool_results_keep)
            if did_clear:
                messages = cleared
                modified = True
        if summarize and self.cfg.summarize_ratio > 0:
            cutoff = _safe_cutoff(messages, self.cfg.summarize_keep_messages)
            if cutoff > 0:
                summary_msg = await self._summarize(model, messages[:cutoff])
                if summary_msg is not None:
                    messages = [summary_msg, *messages[cutoff:]]
                    modified = True
                    summarized = True
        return messages, modified, summarized

    async def _compact_for_overflow(
        self,
        model: BaseChatModel,
        messages: list[BaseMessage],
    ) -> tuple[list[BaseMessage], bool, bool] | None:
        """响应标准 context_length_exceeded：优先清理旧工具，然后摘要旧历史。"""
        cleared, did_clear = _clear_old_tools(messages, self.cfg.tool_results_keep)
        if did_clear:
            return cleared, True, False
        cutoff = _safe_cutoff(messages, self.cfg.summarize_keep_messages)
        if cutoff <= 0:
            return None
        summary_msg = await self._summarize(model, messages[:cutoff])
        if summary_msg is None:
            return None
        return [summary_msg, *messages[cutoff:]], True, True

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse | ExtendedModelResponse]],
    ) -> ModelResponse | ExtendedModelResponse:
        """按水位压缩上下文并在修改时写回图状态；无 usage 时用字符估算兜底触发，调用后更新水位。"""
        model_name, context_window, budget = self._capabilities(request.model)
        effective_messages = list(request.messages)
        modified = False
        summarized = False

        if budget > 0:
            tokens = (
                self._last_input_tokens
                if self._last_input_tokens is not None
                else _estimate_input_tokens(request)
            )
            ratio = tokens / budget
            if self.cfg.target_ratio > 0 and ratio < self.cfg.target_ratio:
                self._summarize_cooldown = False
            should_clear = self.cfg.clear_tools_ratio > 0 and ratio >= self.cfg.clear_tools_ratio
            should_summarize = (
                self.cfg.summarize_ratio > 0
                and ratio >= self.cfg.summarize_ratio
                and not self._summarize_cooldown
            )
            if should_clear or should_summarize:
                effective_messages, did_change, summarized = await self._compact(
                    request.model,
                    effective_messages,
                    clear_tools=should_clear,
                    summarize=should_summarize,
                )
                modified = did_change
                if summarized:
                    self._summarize_cooldown = True

        response: ModelResponse | ExtendedModelResponse | None = None
        retries = 0
        while response is None:
            call_request = request.override(messages=effective_messages) if modified else request
            try:
                response = await handler(call_request)
            except Exception as exc:
                if not is_context_length_exceeded(exc) or retries >= 2:
                    raise
                compacted = await self._compact_for_overflow(request.model, effective_messages)
                if compacted is None:
                    raise
                effective_messages, did_change, did_summarize = compacted
                modified = modified or did_change
                summarized = summarized or did_summarize
                if did_summarize:
                    self._summarize_cooldown = True
                retries += 1

        input_tokens = _response_usage_tokens(response)
        if input_tokens is not None:
            self._last_input_tokens = input_tokens
            self._emit_context(
                input_tokens, model_name, context_window, budget, compacted=summarized,
            )

        if modified:
            model_resp = response.model_response if isinstance(response, ExtendedModelResponse) else response
            return ExtendedModelResponse(
                model_response=model_resp,
                command=Command(update={
                    "messages": [
                        RemoveMessage(id=REMOVE_ALL_MESSAGES),
                        *effective_messages,
                        *model_resp.result,
                    ],
                }),
            )
        return response
