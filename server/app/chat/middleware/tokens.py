"""统计当前有效请求的估算上下文与供应商实际 usage，输出分类数值与自定义流事件。"""

from __future__ import annotations

import json
import math
from collections.abc import Awaitable, Callable, Iterable, Sequence
from itertools import chain
from typing import Any
from uuid import UUID, uuid4

from loguru import logger

from langchain.agents.middleware.types import (
    AgentMiddleware,
    ModelRequest,
    ModelResponse,
)
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.outputs import ChatGeneration, LLMResult
from langchain_core.messages import (
    BaseMessage,
    AIMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
    convert_to_messages,
)
from langchain_core.messages.utils import MessageLikeRepresentation
from langchain_core.tools import BaseTool
from langchain_core.utils.function_calling import convert_to_openai_tool
from langgraph.config import get_stream_writer, get_config
from app.chat.messages import REASONING_CONTEXT, REASONING_FIELDS, project_reasoning


def estimate_text_tokens(text: str) -> int:
    """按英文约四字符、非 ASCII 字符约一个半 Token 估算混合文本。"""
    non_ascii = sum(not char.isascii() for char in text)
    return math.ceil((len(text) - non_ascii) / 4 + non_ascii * 1.5)


def estimate_context(
    messages: Iterable[MessageLikeRepresentation],
    *,
    system_message: SystemMessage | None = None,
    tools: Sequence[BaseTool | dict[str, Any]] = (),
    details: dict[str, int] | None = None,
) -> dict[str, int]:
    """一次遍历当前消息，统计六类上下文及完整工具 Schema。

    Args:
        messages: 已完成动态注入、裁剪和摘要的有效消息。
        system_message: 当前系统提示词。
        tools: 当前可用工具，包含完整的参数 JSON Schema。
        details: 可选的附件与图片子项，已计入所属消息类别。

    Returns:
        文本分类及可选多模态估算值。图片使用低分辨率近似值，仅用于预算观测，不代表真实消耗。
        工具 Schema 按 JSON 文本估算；真实输入输出以供应商 usage 为准。
    """
    breakdown: dict[str, int] = dict.fromkeys(
        ("system", "tools", "summary", "user", "assistant", "tool_results"), 0
    )
    native_messages = convert_to_messages(messages)
    reasoning_context = REASONING_CONTEXT.get()
    if reasoning_context is not None:
        native_messages = project_reasoning(native_messages, reasoning_context)
    current_reasoning_tokens = 0
    for message in (
        chain((system_message,), native_messages) if system_message is not None else native_messages
    ):
        if isinstance(message, SystemMessage):
            category = "system"
        elif isinstance(message, HumanMessage):
            if reasoning_context is None and message.additional_kwargs.get("lc_source") != "summarization":
                current_reasoning_tokens = 0
            category = (
                "summary"
                if message.additional_kwargs.get("lc_source") == "summarization"
                else "user"
            )
        elif isinstance(message, ToolMessage):
            category = "tool_results"
        else:
            category = "assistant"

        tokens = 12 + estimate_text_tokens(message.type + (message.name or ""))
        blocks = [message.content] if isinstance(message.content, str) else message.content
        image_count = 0
        for block in blocks:
            if isinstance(block, str):
                tokens += estimate_text_tokens(block)
            elif isinstance(block, dict) and block.get("type") in {"image", "image_url"}:
                # 仅按低分辨率图片估算；高分辨率裁剪和供应商差异由真实 usage 校正。
                image_count += 1
            else:
                tokens += estimate_text_tokens(json.dumps(block, ensure_ascii=False))
        if isinstance(message, HumanMessage):
            # 图片尚未在模型调用中间件展开时，按引用数量提前计入上下文预算。
            refs = message.additional_kwargs.get("attachment_refs")
            if isinstance(refs, list):
                image_count += len(refs)
        image_tokens = 85 * image_count
        tokens += image_tokens
        if details is not None:
            details["multimodal"] = details.get("multimodal", 0) + image_tokens
            start = message.additional_kwargs.get("attachment_start")
            if isinstance(message, HumanMessage) and isinstance(start, int):
                text = message.text
                details["attachments"] = details.get("attachments", 0) + estimate_text_tokens(text[start:])
        if isinstance(message, AIMessage) and message.tool_calls:
            tokens += estimate_text_tokens(json.dumps(message.tool_calls, ensure_ascii=False))
        if isinstance(message, ToolMessage):
            tokens += estimate_text_tokens(message.tool_call_id)
        # 供应商的推理扩展也会随消息发送，原始 tool_calls 已由归一化字段计算。
        extras = {
            key: value for key, value in message.additional_kwargs.items() if key != "tool_calls"
        }
        if isinstance(message, AIMessage):
            # 仅同轮同源工具调用会回传思考；只计协议思考字段，历史观测标签不发送。
            for key in REASONING_FIELDS:
                if extras.get(key):
                    current_reasoning_tokens += estimate_text_tokens(str(extras[key]))
            extras = {key: value for key, value in extras.items()
                      if key in {"function_call", "refusal"}}
        else:
            extras = {}
        if extras:
            tokens += estimate_text_tokens(json.dumps(extras, ensure_ascii=False))
        breakdown[category] += tokens

    breakdown["assistant"] += current_reasoning_tokens
    for tool in tools or ():
        schema = convert_to_openai_tool(tool)
        breakdown["tools"] += estimate_text_tokens(json.dumps(schema, ensure_ascii=False))
    return breakdown


def count_context_tokens(
    messages: Iterable[MessageLikeRepresentation],
    *,
    system_message: SystemMessage | None = None,
    tools: Sequence[BaseTool | dict[str, Any]] = (),
) -> int:
    """为官方摘要与裁剪提供同口径的独立计数器，不读取展示状态。"""
    return sum(estimate_context(messages, system_message=system_message, tools=tools).values())


class AuxiliaryModelTokens(BaseCallbackHandler):
    """记录文档规划和视觉调用的原生模型事件，支持在 Agent Graph 外使用。"""

    def __init__(self, name: str) -> None:
        """保存日志中的模型用途标签。"""
        self.name = name

    def on_chat_model_start(
        self, serialized: dict[str, Any], messages: list[list[BaseMessage]], *,
        run_id: UUID, **kwargs: Any,
    ) -> None:
        """按本次物理请求实际绑定的工具和输入消息记录分类估算。"""
        tools = kwargs.get("invocation_params", {}).get("tools", ())
        for batch in messages:
            details: dict[str, int] = {}
            breakdown = estimate_context(batch, tools=tools, details=details)
            logger.info("模型输入估算 agent={} call={} tokens={} breakdown={} subsets={}",
                        self.name, run_id, sum(breakdown.values()), breakdown, details)

    def on_llm_end(self, response: LLMResult, *, run_id: UUID, **kwargs: Any) -> None:
        """仅记录供应商实际返回的输入输出计数。"""
        for batch in response.generations:
            for generation in batch:
                if isinstance(generation, ChatGeneration) and isinstance(generation.message, AIMessage):
                    usage = generation.message.usage_metadata
                    if usage:
                        logger.info("模型实际 usage agent={} call={} input={} output={}", self.name,
                                    run_id, usage.get("input_tokens"), usage.get("output_tokens"))


class TokenMiddleware(AgentMiddleware):
    """只观测最终模型请求与真实消耗，不向 Agent State 写入展示数据。"""

    def __init__(self, agent_name: str) -> None:
        """保存统计标签；并行调用由框架 metadata 中的调用 ID 区分。"""
        self.agent_name = agent_name

    def record_context(
        self,
        messages: Iterable[MessageLikeRepresentation],
        *,
        call_id: str,
        system_message: SystemMessage | None = None,
        tools: Sequence[BaseTool | dict[str, Any]] = (),
    ) -> None:
        """使用统一估算口径记录本次模型请求（包括直接调用的摘要模型）。"""
        details: dict[str, int] = {}
        breakdown = estimate_context(messages, system_message=system_message, tools=tools, details=details)
        logger.info("模型输入估算 agent={} call={} tokens={} breakdown={} subsets={}",
                    self.agent_name, call_id, sum(breakdown.values()), breakdown, details)
        metadata = get_config().get("metadata", {})
        payload: dict[str, Any] = {
            "type": "context",
            "agent": self.agent_name,
            "call_id": call_id,
            "parent_call_id": metadata.get("lc_subagent_tool_call_id"),
            "attempt": metadata.get("model_attempt"),
            "estimated": True,
            "context_tokens": sum(breakdown.values()),
            "context_breakdown": breakdown,
        }
        if details:
            # 附件与图片是估算子项，已包含在所属消息分类中，不重复计入总量。
            payload["context_subsets"] = details
        get_stream_writer()(payload)

    def record_usage(self, usage: dict[str, Any] | None, *, call_id: str) -> None:
        """原样上报供应商 usage；没有 usage 时不伪造实际消耗。"""
        if usage is not None:
            logger.info("模型实际 usage agent={} call={} input={} output={}", self.agent_name, call_id,
                        usage.get("input_tokens"), usage.get("output_tokens"))
            get_stream_writer()({
                "type": "usage",
                "agent": self.agent_name,
                "call_id": call_id,
                "usage": dict(usage),
            })

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        """在裁剪、摘要及动态注入后估算输入，并记录真实响应消耗。"""
        metadata = get_config().get("metadata", {})
        call_id = metadata.get("model_call_id") or uuid4().hex
        self.record_context(
            request.messages,
            call_id=call_id,
            system_message=request.system_message,
            tools=request.tools,
        )
        try:
            response = await handler(request)
        except Exception as exc:
            self.record_usage(getattr(exc, "usage_metadata", None), call_id=call_id)
            raise
        for message in response.result:
            if isinstance(message, AIMessage):
                self.record_usage(message.usage_metadata, call_id=call_id)
        return response
