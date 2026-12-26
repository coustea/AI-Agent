"""主 Agent（Tutor）上下文治理中间件：标准 Token 估算、清理/摘要与 SSE 事件。"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Sequence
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
from langchain_core.utils.function_calling import convert_to_openai_tool
from langgraph.config import get_stream_writer
from langgraph.graph.message import REMOVE_ALL_MESSAGES
from langgraph.types import Command
from loguru import logger

from app.agent.llm import ModelRuntime
from app.core.config import ContextSettings
from app.core.logger import error_reason

_CLEARED_TOOL_PLACEHOLDER = "[早先工具结果已清理]"
_SUMMARY_SYSTEM_PROMPT = (
    "你是对话历史摘要器。请将以下较早的对话与工具交互压缩为简洁准确的中文摘要，"
    "保留关键结论、已生成文件路径、用户偏好与未完成事项；不要编造信息，不要输出开场白。"
)
_BREAKDOWN_KEYS = ("system", "tools", "summary", "user", "assistant", "tool_results")


def _count_text(value: str) -> int:
    """按 UTF-8 字节数做无依赖的近似 Token 估算，不阻塞离线运行。"""
    return max(1, len(value.encode("utf-8")) // 4) if value else 0


def estimate_messages(
    messages: Sequence[BaseMessage],
    *,
    system_prompt: str | SystemMessage | None = None,
    tools: Sequence[Any] | None = None,
) -> tuple[int, dict[str, int]]:
    """用无依赖的近似字节/4估算消息、系统提示与工具定义的输入 Token。"""
    breakdown = {key: 0 for key in _BREAKDOWN_KEYS}
    if isinstance(system_prompt, SystemMessage):
        breakdown["system"] += _count_text(str(system_prompt.text)) + 4
    elif isinstance(system_prompt, str) and system_prompt:
        breakdown["system"] += _count_text(system_prompt) + 4
    if tools:
        schemas = [
            item if isinstance(item, dict) else convert_to_openai_tool(item)
            for item in tools
        ]
        breakdown["tools"] += _count_text(json.dumps(schemas, ensure_ascii=False, default=str))
    for message in messages:
        if isinstance(message, ToolMessage):
            bucket = "tool_results"
        elif isinstance(message, HumanMessage):
            bucket = "summary" if message.additional_kwargs.get("lc_source") == "summarization" else "user"
        elif isinstance(message, AIMessage):
            bucket = "assistant"
        elif isinstance(message, SystemMessage):
            bucket = "system"
        else:
            bucket = "user"
        text = str(message.text)
        if isinstance(message, AIMessage) and message.tool_calls:
            text += json.dumps(message.tool_calls, ensure_ascii=False, default=str)
        breakdown[bucket] += _count_text(text) + 4
    return sum(breakdown.values()), breakdown


def estimate_context_facts(
    runtime: ModelRuntime,
    messages: Sequence[BaseMessage],
    *,
    model: str | None = None,
    system_prompt: str | SystemMessage | None = None,
    tools: Sequence[Any] | None = None,
) -> dict[str, Any]:
    """按当前运行时预算与标准消息估算返回上下文事实。"""
    input_tokens, breakdown = estimate_messages(
        messages, system_prompt=system_prompt, tools=tools,
    )
    capabilities = runtime.capabilities_for(model)
    budget = capabilities.input_budget or max(1, capabilities.context_window - capabilities.max_output_tokens)
    return {
        "model": model or runtime.model,
        "input_tokens": input_tokens,
        "input_budget": budget,
        "context_window": capabilities.context_window,
        "exceeds": input_tokens > budget,
        "breakdown": breakdown,
    }


def _clear_old_tools(messages: list[BaseMessage], keep: int) -> tuple[list[BaseMessage], bool]:
    """清理除最近 keep 条外的旧工具结果与对应调用参数，不原地修改输入消息。"""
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
        if idx in drop_indices and isinstance(msg, ToolMessage) and msg.content != _CLEARED_TOOL_PLACEHOLDER:
            updated.append(msg.model_copy(update={"content": _CLEARED_TOOL_PLACEHOLDER}))
            changed = True
        elif isinstance(msg, AIMessage) and msg.tool_calls and drop_call_ids:
            new_calls = []
            call_changed = False
            for call in msg.tool_calls:
                if call.get("id") in drop_call_ids and call.get("args"):
                    new_calls.append({**call, "args": {}})
                    call_changed = True
                else:
                    new_calls.append(call)
            if call_changed:
                updated.append(msg.model_copy(update={"tool_calls": new_calls}))
                changed = True
            else:
                updated.append(msg)
        else:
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


def _format_messages_for_summary(messages: list[BaseMessage]) -> str:
    """把待摘要历史转为紧凑纯文本供摘要模型压缩。"""
    lines: list[str] = []
    for msg in messages:
        if isinstance(msg, HumanMessage):
            role = "摘要" if msg.additional_kwargs.get("lc_source") == "summarization" else "用户"
        elif isinstance(msg, AIMessage):
            role = "助手"
        elif isinstance(msg, ToolMessage):
            role = f"工具({msg.name or 'tool'})"
        else:
            role = msg.type
        text = str(msg.text).strip()
        if text:
            lines.append(f"[{role}] {text[:4000]}")
    return "\n\n".join(lines)


def _response_usage_tokens(response: ModelResponse | ExtendedModelResponse) -> int | None:
    """读取标准 usage_metadata 中的输入 Token，供 SSE 更新最终水位。"""
    model_resp = response.model_response if isinstance(response, ExtendedModelResponse) else response
    for msg in reversed(model_resp.result):
        if isinstance(msg, AIMessage) and isinstance(msg.usage_metadata, dict):
            tokens = msg.usage_metadata.get("input_tokens")
            if isinstance(tokens, int) and not isinstance(tokens, bool) and tokens >= 0:
                return tokens
    return None


class MainContextMiddleware(AgentMiddleware):
    """仅作用于主 Agent（Tutor）的上下文计量、动态清理、历史摘要与实时推送中间件。"""

    def __init__(self, runtime: ModelRuntime, cfg: ContextSettings) -> None:
        self.runtime = runtime
        self.cfg = cfg

    def _emit_context(self, facts: dict[str, Any], *, compacted: bool = False) -> None:
        """向当前运行 SSE 流推送主 Agent 上下文占用快照；无流上下文时静默跳过。"""
        try:
            writer = get_stream_writer()
        except (KeyError, RuntimeError):
            return
        event: dict[str, Any] = {
            "type": "context",
            "model": str(facts.get("model") or self.runtime.model),
            "input_tokens": int(facts["input_tokens"]),
            "input_budget": int(facts["input_budget"]),
            "context_window": int(facts["context_window"]),
            "exceeds": bool(facts.get("exceeds", facts["input_tokens"] > facts["input_budget"])),
            "clear_tools_ratio": self.cfg.clear_tools_ratio,
            "summarize_ratio": self.cfg.summarize_ratio,
            "compacted": compacted,
        }
        if isinstance(facts.get("breakdown"), dict):
            event["breakdown"] = dict(facts["breakdown"])
        writer(event)

    def _estimate(self, request: ModelRequest, messages: list[BaseMessage]) -> dict[str, Any]:
        return estimate_context_facts(
            self.runtime,
            messages,
            model=getattr(request.model, "model_name", None),
            system_prompt=request.system_message,
            tools=request.tools,
        )

    async def _summarize(self, model: BaseChatModel, messages: list[BaseMessage]) -> HumanMessage | None:
        """使用非流式模型副本将早先历史压缩为单条摘要消息。"""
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

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse | ExtendedModelResponse]],
    ) -> ModelResponse | ExtendedModelResponse:
        """调用前按标准消息估算水位并清理/摘要，调用后按标准 usage 更新水位。"""
        effective_messages = list(request.messages)
        modified = False
        summarized = False

        facts = self._estimate(request, effective_messages)
        self._emit_context(facts)
        budget = facts["input_budget"]
        ratio = facts["input_tokens"] / budget if budget > 0 else 0.0

        if self.cfg.clear_tools_ratio > 0 and ratio >= self.cfg.clear_tools_ratio:
            cleared, did_clear = _clear_old_tools(effective_messages, self.cfg.tool_results_keep)
            if did_clear:
                effective_messages = cleared
                modified = True
                facts = self._estimate(request, effective_messages)
                self._emit_context(facts)
                budget = facts["input_budget"]
                ratio = facts["input_tokens"] / budget if budget > 0 else 0.0

        if self.cfg.summarize_ratio > 0 and (
            ratio >= self.cfg.summarize_ratio or bool(facts.get("exceeds"))
        ):
            cutoff = _safe_cutoff(effective_messages, self.cfg.summarize_keep_messages)
            if cutoff > 0:
                summary_msg = await self._summarize(request.model, effective_messages[:cutoff])
                if summary_msg is not None:
                    effective_messages = [summary_msg, *effective_messages[cutoff:]]
                    modified = True
                    summarized = True
                    facts = self._estimate(request, effective_messages)
                    self._emit_context(facts, compacted=True)

        call_request = request.override(messages=effective_messages) if modified else request
        response = await handler(call_request)

        if (tokens := _response_usage_tokens(response)) is not None:
            facts = {**facts, "input_tokens": tokens}
            facts["exceeds"] = tokens > facts["input_budget"]
            self._emit_context(facts, compacted=summarized)

        if summarized:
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
