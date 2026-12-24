"""主 Agent（Tutor）专属上下文治理中间件：实测水位、按后端策略清理/摘要并推送 SSE 事件。"""

from __future__ import annotations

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

from app.agent.model.client import (
    ReasoningChatOpenAI,
    estimate_context,
    serialize_context_payload,
)
from app.agent.model.runtime import ModelRuntime
from app.core.config import ContextSettings
from app.core.logger import error_reason

_CLEARED_TOOL_PLACEHOLDER = "[早先工具结果已清理]"
_SUMMARY_SYSTEM_PROMPT = (
    "你是对话历史摘要器。请将以下较早的对话与工具交互压缩为简洁准确的中文摘要，"
    "保留关键结论、已生成文件路径、用户偏好与未完成事项；不要编造信息，不要输出开场白。"
)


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


def _extract_response_context(
    response: ModelResponse | ExtendedModelResponse,
) -> dict[str, Any] | None:
    """从主模型响应的最后一条 AIMessage 中提取网关上下文事实。"""
    model_resp = response.model_response if isinstance(response, ExtendedModelResponse) else response
    for msg in reversed(model_resp.result):
        if isinstance(msg, AIMessage):
            ctx = msg.response_metadata.get("model_gate_context")
            if isinstance(ctx, dict):
                return ctx
    return None


class MainContextMiddleware(AgentMiddleware):
    """仅作用于主 Agent（Tutor）的上下文计量、动态清理、历史摘要与实时推送中间件。"""

    def __init__(self, runtime: ModelRuntime, cfg: ContextSettings) -> None:
        """保存本轮模型运行时与后端上下文策略配置。"""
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

    async def _estimate(self, request: ModelRequest, messages: list[BaseMessage]) -> dict[str, Any] | None:
        """按当前最终请求口径调用 ModelGate 无状态估算接口。"""
        payload = serialize_context_payload(
            messages,
            system_prompt=request.system_message,
            tools=request.tools,
            tool_choice=request.tool_choice,
            model=self.runtime.model,
        )
        return await estimate_context(self.runtime, payload)

    async def _summarize(self, model: BaseChatModel, messages: list[BaseMessage]) -> HumanMessage | None:
        """使用不记用量的轻量模型副本将早先历史压缩为单条摘要消息。"""
        transcript = _format_messages_for_summary(messages)
        if not transcript:
            return None
        summary_model = (
            model.model_copy(update={"record_usage": False, "streaming": False})
            if isinstance(model, ReasoningChatOpenAI)
            else model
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
        """在主模型调用前向 ModelGate 实测水位并按策略清理或摘要，调用后更新最终水位。"""
        effective_messages = list(request.messages)
        modified = False
        summarized = False

        facts = await self._estimate(request, effective_messages)
        if facts is not None:
            self._emit_context(facts)
            budget = facts["input_budget"]
            ratio = facts["input_tokens"] / budget if budget > 0 else 0.0

            if self.cfg.clear_tools_ratio > 0 and ratio >= self.cfg.clear_tools_ratio:
                cleared, did_clear = _clear_old_tools(effective_messages, self.cfg.tool_results_keep)
                if did_clear:
                    effective_messages = cleared
                    modified = True
                    rechecked = await self._estimate(request, effective_messages)
                    if rechecked is not None:
                        facts = rechecked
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
                        rechecked = await self._estimate(request, effective_messages)
                        if rechecked is not None:
                            facts = rechecked
                            self._emit_context(facts, compacted=True)

        call_request = request.override(messages=effective_messages) if modified else request
        response = await handler(call_request)

        resp_ctx = _extract_response_context(response)
        if resp_ctx is not None:
            self._emit_context(resp_ctx, compacted=summarized)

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
