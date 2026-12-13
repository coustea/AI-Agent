"""估算定稿消息的文本成本；消息变更显式失效，图片入口当前返回零。"""

from __future__ import annotations

import json
import math
from collections.abc import Iterable, Sequence
from itertools import chain
from typing import Any
from weakref import finalize, ref

from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
    convert_to_messages,
)
from langchain_core.messages.utils import MessageLikeRepresentation
from langchain_core.tools import BaseTool
from langchain_core.utils.function_calling import convert_to_openai_tool

_TOOL_SCHEMA_TOKENS: dict[int, tuple[ref[BaseTool], int]] = {}
TEXT_TOKEN_CACHE = "_text_token_estimate"
IMAGE_CAPTION_FLAG = "image_caption"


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
        details: 可选的附件文本子项，已计入所属消息类别。

    Returns:
        文本分类及附件文本子项。图片与其他二进制块跳过。
        工具 Schema 按 JSON 文本估算；真实输入输出以供应商 usage 为准。
    """
    breakdown: dict[str, int] = dict.fromkeys(
        ("system", "tools", "summary", "user", "assistant", "tool_results"), 0
    )
    inputs = chain((system_message,), messages) if system_message is not None else messages
    for item in inputs:
        # 图内消息已是原生对象，只有框架传来的字典或元组需要转换。
        message = item if isinstance(item, BaseMessage) else convert_to_messages([item])[0]
        if isinstance(message, SystemMessage):
            category = "system"
        elif isinstance(message, HumanMessage):
            category = "summary" if message.additional_kwargs.get("lc_source") == "summarization" else "user"
        elif isinstance(message, ToolMessage):
            category = "tool_results"
        else:
            category = "assistant"
        tokens, attachments = estimate_message_tokens(message)
        breakdown[category] += tokens
        if details is not None:
            details["attachments"] = details.get("attachments", 0) + attachments

    for tool in tools or ():
        breakdown["tools"] += estimate_tool_tokens(tool)
    return breakdown


def _text_sig(text: str, *, is_attachment: bool = False) -> list[Any]:
    """提取单段文本的 O(1) 结构指纹（长度、首尾切片及附件标记），绝不扫描全文。"""
    return [len(text), text[:16], text[-16:], is_attachment]


def _is_attachment_text_block(block: dict[str, Any]) -> bool:
    """判断文本块是否属于需计入 attachments 子项的附件正文（排除临时图片身份说明）。"""
    extras = block.get("extras")
    return isinstance(extras, dict) and bool(extras.get("attachment_id")) and not bool(extras.get(IMAGE_CAPTION_FLAG))


def _content_sig(content: Any) -> list[Any]:
    """提取参与文本估值的正文 O(1) 结构指纹；忽略图片等零成本媒体块，绝不扫描正文或 Base64。"""
    if isinstance(content, str):
        return [_text_sig(content)]
    if isinstance(content, list):
        sig: list[Any] = []
        for block in content:
            if isinstance(block, str):
                sig.append(_text_sig(block))
            elif isinstance(block, dict):
                kind = str(block.get("type", ""))
                if kind in {"image", "image_url", "file", "audio", "video"}:
                    continue
                if kind == "text":
                    sig.append(_text_sig(str(block.get("text") or ""), is_attachment=_is_attachment_text_block(block)))
                else:
                    sig.append([kind, len(block), _is_attachment_text_block(block)])
            else:
                sig.append(_text_sig(str(block)))
        return sig
    return []


def _fields_sig(message: BaseMessage) -> list[Any]:
    """提取协议字段 O(1) 结构指纹，感知外部框架 model_copy 对工具参数的修改。"""
    sig: list[Any] = [message.type, message.name or ""]
    if isinstance(message, AIMessage):
        calls_sig = [
            [
                str(call.get("id", "")),
                str(call.get("name", "")),
                len(call.get("args") or {}),
                sum(len(v) if isinstance(v, str) else 1 for v in (call.get("args") or {}).values()),
            ]
            for call in (message.tool_calls or ())
        ]
        extras_sig = [
            [k, len(str(message.additional_kwargs.get(k, "")))]
            for k in ("reasoning", "reasoning_content", "function_call", "refusal")
            if k in message.additional_kwargs
        ]
        sig.extend([calls_sig, extras_sig])
    elif isinstance(message, ToolMessage):
        sig.append(message.tool_call_id)
    return sig


def estimate_message_tokens(message: BaseMessage) -> tuple[int, int]:
    """复用已保存的正文和协议成本，缓存失效或结构变更后只重算对应部分。"""
    cached = message.response_metadata.get(TEXT_TOKEN_CACHE, {})
    cur_content_sig = _content_sig(message.content)
    cur_fields_sig = _fields_sig(message)
    if "content_tokens" not in cached or (
        "content_sig" in cached and cached["content_sig"] != cur_content_sig
    ):
        content_tokens: list[int] = []
        attachments = 0
        media = 0
        blocks = [message.content] if isinstance(message.content, str) else message.content
        for block in blocks:
            if isinstance(block, str):
                text = block
            elif not isinstance(block, dict):
                text = str(block)
            elif block.get("type") in {"image", "image_url"}:
                media += estimate_image_tokens(block)
                continue
            elif block.get("type") in {"file", "audio", "video"}:
                continue
            elif block.get("type") == "text":
                text = str(block.get("text") or "")
            else:
                text = json.dumps({k: v for k, v in block.items() if k != "extras"}, ensure_ascii=False)
            cost = estimate_text_tokens(text)
            content_tokens.append(cost)
            if isinstance(block, dict) and _is_attachment_text_block(block):
                attachments += cost
        cached = {
            **cached,
            "content_tokens": content_tokens,
            "attachments": attachments,
            "media": media,
            "content_sig": cur_content_sig,
        }
    if "field_tokens" not in cached or (
        "fields_sig" in cached and cached["fields_sig"] != cur_fields_sig
    ):
        fields = [message.type + (message.name or "")]
        if isinstance(message, AIMessage):
            if message.tool_calls:
                fields.append(json.dumps(message.tool_calls, ensure_ascii=False))
            extras = {k: v for k, v in message.additional_kwargs.items()
                      if k in {"reasoning", "reasoning_content", "function_call", "refusal"}}
            if extras:
                fields.append(json.dumps(extras, ensure_ascii=False))
        if isinstance(message, ToolMessage):
            fields.append(message.tool_call_id)
        cached = {
            **cached,
            "field_tokens": sum(estimate_text_tokens(text) for text in fields),
            "fields_sig": cur_fields_sig,
        }
    if cached is not message.response_metadata.get(TEXT_TOKEN_CACHE):
        message.response_metadata = {**message.response_metadata, TEXT_TOKEN_CACHE: cached}
    return 12 + sum(cached["content_tokens"]) + cached["field_tokens"] + cached["media"], cached["attachments"]


def estimate_image_tokens(block: dict[str, Any]) -> int:
    """预留图片估算入口；当前不读取图片或编码内容，统一返回零。"""
    return 0


def replace_message[MessageT: BaseMessage](message: MessageT, **changes: Any) -> MessageT:
    """生成新的历史消息，并沿用与框架消息变更相同的估值规则。"""
    return reconcile_message(message.model_copy(update=changes), message)


def count_context_tokens(
    messages: Iterable[MessageLikeRepresentation],
    *,
    system_message: SystemMessage | None = None,
    tools: Sequence[BaseTool | dict[str, Any]] = (),
) -> int:
    """为官方摘要与裁剪提供同口径的独立计数器，不读取展示状态。"""
    return sum(estimate_context(messages, system_message=system_message, tools=tools).values())


def reconcile_message[MessageT: BaseMessage](message: MessageT, original: BaseMessage | None) -> MessageT:
    """校正新消息继承的旧估值，只清除受变更影响的部分。"""
    if original is None or message is original:
        return message
    inherited = message.response_metadata.get(TEXT_TOKEN_CACHE)
    if inherited is None or inherited is not original.response_metadata.get(TEXT_TOKEN_CACHE):
        return message
    content_changed = message.content is not original.content
    fields_changed = message.type != original.type or message.name != original.name
    if isinstance(message, AIMessage) and isinstance(original, AIMessage):
        fields_changed |= (
            message.additional_kwargs is not original.additional_kwargs
            or message.tool_calls is not original.tool_calls
        )
    elif isinstance(message, ToolMessage) and isinstance(original, ToolMessage):
        fields_changed |= message.tool_call_id != original.tool_call_id
    if not content_changed and not fields_changed:
        return message
    cached = dict(inherited)
    if content_changed:
        for key in ("content_tokens", "attachments", "media"):
            cached.pop(key, None)
    if fields_changed:
        cached.pop("field_tokens", None)
    return message.model_copy(update={"response_metadata": {**message.response_metadata, TEXT_TOKEN_CACHE: cached}})
