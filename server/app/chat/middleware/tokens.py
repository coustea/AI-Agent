"""统计当前有效请求的估算上下文与供应商实际 usage，结果仅通过自定义流输出。"""

from __future__ import annotations

import json
import math
from collections.abc import Awaitable, Callable, Iterable, Sequence
from itertools import chain
from typing import Any
from uuid import uuid4

from langchain.agents.middleware.types import (
    AgentMiddleware,
    ModelRequest,
    ModelResponse,
)
from langchain_core.messages import (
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
from app.chat.messages import REASONING_CONTEXT, project_reasoning


def estimate_text_tokens(text: str) -> int:
    """按英文约四字符、非 ASCII 字符约一个半 Token 估算混合文本。"""
    non_ascii = sum(not char.isascii() for char in text)
    return math.ceil((len(text) - non_ascii) / 4 + non_ascii * 1.5)


def estimate_context(
    messages: Iterable[MessageLikeRepresentation],
    *,
    system_message: SystemMessage | None = None,
    tools: Sequence[BaseTool | dict[str, Any]] = (),
) -> dict[str, int]:
    """一次遍历当前消息，统计六类上下文及完整工具 Schema。

    Args:
        messages: 已完成动态注入、裁剪和摘要的有效消息。
        system_message: 当前系统提示词。
        tools: 当前可用工具，包含完整的参数 JSON Schema。

    Returns:
        六类估算值。每条消息计入 12 Token 协议开销，图片按 85 Token 估算。
        工具 Schema 按实际 JSON 文本计数，不按实际 usage 缩放。
    """
    breakdown: dict[str, int] = dict.fromkeys(
        ("system", "tools", "summary", "user", "assistant", "tool_results"), 0
    )
    native_messages = convert_to_messages(messages)
    reasoning_context = REASONING_CONTEXT.get()
    if reasoning_context is not None:
        native_messages = project_reasoning(native_messages, *reasoning_context)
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
        for block in blocks:
            if isinstance(block, str):
                tokens += estimate_text_tokens(block)
            elif block.get("type") in {"image", "image_url"}:
                # 图片的传输编码长度与模型消耗无关，使用明确的低分辨率估算。
                tokens += 85
            else:
                tokens += estimate_text_tokens(json.dumps(block, ensure_ascii=False))
        if isinstance(message, AIMessage) and message.tool_calls:
            tokens += estimate_text_tokens(json.dumps(message.tool_calls, ensure_ascii=False))
        if isinstance(message, ToolMessage):
            tokens += estimate_text_tokens(message.tool_call_id)
        # 供应商的推理扩展也会随消息发送，原始 tool_calls 已由归一化字段计算。
        extras = {
            key: value for key, value in message.additional_kwargs.items() if key != "tool_calls"
        }
        if isinstance(message, AIMessage):
            # 已按全局协议投影回传范围；只计协议思考字段，历史观测标签不发送。
            reasoning = extras.get("protocol_reasoning") or extras.get("reasoning_content") or extras.get("reasoning")
            if reasoning:
                current_reasoning_tokens += estimate_text_tokens(str(reasoning))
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


class TokenMiddleware(AgentMiddleware):
    """只观测最终模型请求与真实消耗，不向 Agent State 写入展示数据。"""

    def __init__(self, agent_name: str) -> None:
        """保存统计标签；并行调用由框架 metadata 中的调用 ID 区分。"""
        self.agent_name = agent_name

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        """在调用前发送估算上下文，成功后补充原始 usage 并原样返回响应。

        Args:
            request: 即将发送给模型的有效请求。
            handler: 框架归一化的模型调用入口。

        Returns:
            原始模型响应，其余中间件的 Command 由框架继续合并。
        """
        writer = get_stream_writer()
        breakdown = estimate_context(
            request.messages,
            system_message=request.system_message,
            tools=request.tools,
        )
        metadata = get_config().get("metadata", {})
        call_id = metadata.get("model_call_id") or uuid4().hex
        metrics = {
            "call_id": call_id,
            "parent_call_id": metadata.get("lc_subagent_tool_call_id"),
            "attempt": metadata.get("model_attempt"),
            "estimated": True,
            "type": "context",
            "agent": self.agent_name,
            "context_tokens": sum(breakdown.values()),
            "context_breakdown": breakdown,
        }
        writer(metrics)
        try:
            response = await handler(request)
        except Exception as exc:
            usage = getattr(exc, "usage_metadata", None)
            if usage is not None:
                writer({"type": "usage", "agent": self.agent_name,
                        "call_id": call_id, "usage": dict(usage)})
            raise
        for message in response.result:
            if isinstance(message, AIMessage) and message.usage_metadata is not None:
                writer({"type": "usage", "agent": self.agent_name,
                        "call_id": call_id, "usage": dict(message.usage_metadata)})
        return response
