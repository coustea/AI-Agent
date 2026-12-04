"""统计当前有效请求的估算上下文与供应商实际 usage，输出分类数值与自定义流事件。"""

from __future__ import annotations

import json
import math
from collections.abc import Iterable, Sequence
from itertools import chain
from typing import Any
from uuid import UUID
from weakref import finalize, ref

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
    convert_to_messages,
)
from langchain_core.messages.utils import MessageLikeRepresentation
from langchain_core.outputs import ChatGeneration, LLMResult
from langchain_core.tools import BaseTool
from langchain_core.utils.function_calling import convert_to_openai_tool
from langgraph.config import get_config, get_stream_writer
from loguru import logger

from app.chat.messages import (
    REASONING_CONTEXT,
    REASONING_FIELDS,
    project_reasoning,
    redact_data_url,
)
from app.logger import CURRENT_CALL_ID, error_reason, log_exception

_TOOL_SCHEMA_TOKENS: dict[int, tuple[ref[BaseTool], int]] = {}
IMAGE_TOKEN_ESTIMATE = 512


def estimate_tool_tokens(tool: BaseTool | dict[str, Any]) -> int:
    """估算单个工具完整 JSON Schema 的 Token 数，并对静态工具实例缓存结果。"""
    if isinstance(tool, BaseTool):
        key = id(tool)
        entry = _TOOL_SCHEMA_TOKENS.get(key)
        if entry is not None and entry[0]() is tool:
            return entry[1]
        schema = convert_to_openai_tool(tool)
        tokens = estimate_text_tokens(json.dumps(schema, ensure_ascii=False))
        _TOOL_SCHEMA_TOKENS[key] = (ref(tool), tokens)
        finalize(tool, _TOOL_SCHEMA_TOKENS.pop, key, None)
        return tokens
    schema = convert_to_openai_tool(tool)
    return estimate_text_tokens(json.dumps(schema, ensure_ascii=False))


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
                cleaned = redact_data_url(block)
                tokens += estimate_text_tokens(cleaned)
                image_count += cleaned.count("[omitted]")
            elif isinstance(block, dict) and block.get("type") in {"image", "image_url"}:
                # 使用保守常量估算视觉 Token，不把 Base64 按普通文本计算。
                image_count += 1
            else:
                cleaned = redact_data_url(json.dumps(block, ensure_ascii=False))
                tokens += estimate_text_tokens(cleaned)
                image_count += cleaned.count("[omitted]")
        if isinstance(message, HumanMessage) and image_count == 0:
            # 图片尚未在模型调用前展开时，按引用数量计入上下文预算，避免展开后重复计数。
            refs = message.additional_kwargs.get("attachment_refs")
            if isinstance(refs, list):
                image_count += len(refs)
        image_tokens = IMAGE_TOKEN_ESTIMATE * image_count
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
        breakdown["tools"] += estimate_tool_tokens(tool)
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
            logger.bind(agent=self.name, call_id=str(run_id), parent_call_id=CURRENT_CALL_ID.get()).debug(
                "模型输入估算 tokens={} breakdown={} subsets={}", sum(breakdown.values()), breakdown, details,
            )

    def on_llm_end(self, response: LLMResult, *, run_id: UUID, **kwargs: Any) -> None:
        """仅记录供应商实际返回的输入输出计数。"""
        for batch in response.generations:
            for generation in batch:
                if isinstance(generation, ChatGeneration) and isinstance(generation.message, AIMessage):
                    usage = generation.message.usage_metadata
                    if usage:
                        logger.bind(agent=self.name, call_id=str(run_id), parent_call_id=CURRENT_CALL_ID.get()).info(
                            "模型实际 usage input={} output={}", usage.get("input_tokens"), usage.get("output_tokens"),
                        )

    def on_llm_error(self, error: BaseException, *, run_id: UUID, **kwargs: Any) -> None:
        """记录图外辅助模型的物理请求错误，避免重试或回退隐藏原始异常。"""
        log_exception(
            error, "辅助模型请求失败；原因：{}", error_reason(error), level="WARNING",
            agent=self.name, call_id=str(run_id), parent_call_id=CURRENT_CALL_ID.get(),
        )


def emit_context_metrics(
    agent_name: str,
    messages: Iterable[MessageLikeRepresentation],
    *,
    call_id: str,
    system_message: SystemMessage | None = None,
    tools: Sequence[BaseTool | dict[str, Any]] = (),
    attempt: int | None = None,
) -> None:
    """使用统一估算口径记录本次模型请求，并推送给事件流（无状态纯函数）。"""
    details: dict[str, int] = {}
    breakdown = estimate_context(messages, system_message=system_message, tools=tools, details=details)
    logger.bind(agent=agent_name, call_id=call_id).debug(
        "模型输入估算 tokens={} breakdown={} subsets={}",
        sum(breakdown.values()),
        breakdown,
        details,
    )
    metadata = get_config().get("metadata", {})
    payload: dict[str, Any] = {
        "type": "context",
        "agent": agent_name,
        "call_id": call_id,
        "parent_call_id": metadata.get("lc_subagent_tool_call_id"),
        "attempt": attempt if attempt is not None else metadata.get("model_attempt"),
        "estimated": True,
        "context_tokens": sum(breakdown.values()),
        "context_breakdown": breakdown,
    }
    if details:
        # 附件与图片是估算子项，已包含在所属消息分类中，不重复计入总量。
        payload["context_subsets"] = details
    get_stream_writer()(payload)


def emit_usage_metrics(
    agent_name: str,
    usage: dict[str, Any] | None,
    *,
    call_id: str,
) -> None:
    """原样上报供应商真实 usage；没有 usage 时不伪造实际消耗。"""
    if usage is None:
        return
    logger.bind(agent=agent_name, call_id=call_id).info(
        "模型实际 usage input={} output={}",
        usage.get("input_tokens"),
        usage.get("output_tokens"),
    )
    get_stream_writer()({
        "type": "usage",
        "agent": agent_name,
        "call_id": call_id,
        "usage": dict(usage),
    })
