"""统一上下文 Token 估值：文本、工具 Schema 与图片固定成本，能力感知统计实际可发送内容。"""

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

# 工具实例身份 → (弱引用, token 数)：弱引用防止缓存阻止工具对象被回收，finalize 负责清理条目。
_TOOL_SCHEMA_TOKENS: dict[int, tuple[ref[BaseTool], int]] = {}
# 估值结果写回消息 response_metadata 的键名，消息变更时由 reconcile_message 局部失效。
TEXT_TOKEN_CACHE = "_text_token_estimate"
# 兼容引用临时标记（旧数据可能携带，不影响估值）。
IMAGE_CAPTION_FLAG = "image_caption"
# 图片按固定工程估值计入，不代表供应商精确 Token 数或硬上限。
IMAGE_TOKEN_ESTIMATE = 1024
# 除正文外同样会进入模型请求的协议字段。
_FIELD_EXTRA_KEYS = ("reasoning", "reasoning_content", "function_call", "refusal")
_MEDIA_BLOCK_TYPES = frozenset({"image", "image_url", "file", "audio", "video"})
_IMAGE_BLOCK_TYPES = frozenset({"image", "image_url"})


def estimate_tool_tokens(tool: BaseTool | dict[str, Any]) -> int:
    """估算单个工具完整 JSON Schema 的 Token 数，并对静态工具实例缓存结果。"""
    if isinstance(tool, BaseTool):
        key = id(tool)
        entry = _TOOL_SCHEMA_TOKENS.get(key)
        if entry is not None and entry[0]() is tool:
            return entry[1]
    tokens = estimate_text_tokens(json.dumps(convert_to_openai_tool(tool), ensure_ascii=False))
    if isinstance(tool, BaseTool):
        key = id(tool)
        _TOOL_SCHEMA_TOKENS[key] = (ref(tool), tokens)
        finalize(tool, _TOOL_SCHEMA_TOKENS.pop, key, None)
    return tokens


def estimate_text_tokens(text: str) -> int:
    """按英文约四字符、非 ASCII 字符约一个半 Token 估算混合文本。"""
    non_ascii = sum(not char.isascii() for char in text)
    return math.ceil((len(text) - non_ascii) / 4 + non_ascii * 1.5)


def estimate_image_tokens() -> int:
    """返回单张图片块的固定保守估值，不读取图片内容或计算哈希。"""
    return IMAGE_TOKEN_ESTIMATE


def estimate_context(
    messages: Iterable[MessageLikeRepresentation],
    *,
    system_message: SystemMessage | None = None,
    tools: Sequence[BaseTool | dict[str, Any]] = (),
    details: dict[str, int] | None = None,
    image_inputs: bool = True,
) -> dict[str, int]:
    """一次遍历当前可发送消息，统计六类上下文及完整工具 Schema。

    Args:
        messages: 当前实际发送或待裁剪的消息序列。
        system_message: 当前系统提示词。
        tools: 当前实际披露给模型的工具 Schema。
        details: 可选的附件文本子项，已计入所属消息类别。
        image_inputs: 当前模型是否能接收图片块；纯文本模型不计图片视觉成本。
    """
    breakdown: dict[str, int] = dict.fromkeys(
        ("system", "tools", "summary", "user", "assistant", "tool_results"), 0
    )
    inputs = chain((system_message,), messages) if system_message is not None else messages
    for item in inputs:
        message = item if isinstance(item, BaseMessage) else convert_to_messages([item])[0]
        if isinstance(message, SystemMessage):
            category = "system"
        elif isinstance(message, HumanMessage):
            category = "summary" if message.additional_kwargs.get("lc_source") == "summarization" else "user"
        elif isinstance(message, ToolMessage):
            category = "tool_results"
        else:
            category = "assistant"
        tokens, attachments = estimate_message_tokens(message, image_inputs=image_inputs)
        breakdown[category] += tokens
        if details is not None:
            details["attachments"] = details.get("attachments", 0) + attachments
            if image_inputs:
                details["images"] = details.get("images", 0) + _image_count(message)
    for tool in tools or ():
        breakdown["tools"] += estimate_tool_tokens(tool)
    return breakdown


def _image_count(message: BaseMessage) -> int:
    """统计消息内图片块数量，不读取 Base64 正文。"""
    content = message.content
    if not isinstance(content, list):
        return 0
    return sum(
        1 for block in content
        if isinstance(block, dict) and block.get("type") in _IMAGE_BLOCK_TYPES
    )


def _text_sig(text: str, *, is_attachment: bool = False) -> list[Any]:
    """提取单段文本的 O(1) 结构指纹（长度、首尾切片及附件标记），绝不扫描全文。"""
    return [len(text), text[:16], text[-16:], is_attachment]


def _is_attachment_text_block(block: dict[str, Any]) -> bool:
    """判断文本块是否属于需计入 attachments 子项的附件正文。"""
    extras = block.get("extras")
    return isinstance(extras, dict) and bool(extras.get("attachment_id")) and not bool(extras.get(IMAGE_CAPTION_FLAG))


def _content_sig(content: Any) -> list[Any]:
    """提取文本与媒体类型的 O(1) 结构指纹；不扫描正文或 Base64。"""
    if isinstance(content, str):
        return [_text_sig(content)]
    if isinstance(content, list):
        sig: list[Any] = []
        for block in content:
            if isinstance(block, str):
                sig.append(_text_sig(block))
            elif isinstance(block, dict):
                kind = str(block.get("type", ""))
                if kind in _MEDIA_BLOCK_TYPES:
                    sig.append([kind])
                elif kind == "text":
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
            for k in _FIELD_EXTRA_KEYS
            if k in message.additional_kwargs
        ]
        sig.extend([calls_sig, extras_sig])
    elif isinstance(message, ToolMessage):
        sig.append(message.tool_call_id)
    return sig


def estimate_message_tokens(
    message: BaseMessage, *, image_inputs: bool = True,
) -> tuple[int, int]:
    """复用已保存的正文成本，按当前模型图片能力计算媒体成本并返回 (总 Token, 附件文本)。"""
    cached = message.response_metadata.get(TEXT_TOKEN_CACHE, {})
    cur_content_sig = _content_sig(message.content)
    cur_fields_sig = _fields_sig(message)
    if "content_tokens" not in cached or (
        "content_sig" in cached and cached["content_sig"] != cur_content_sig
    ):
        content_tokens: list[int] = []
        attachments = 0
        media_types: list[str] = []
        blocks = [message.content] if isinstance(message.content, str) else message.content
        for block in blocks:
            if isinstance(block, str):
                text = block
            elif not isinstance(block, dict):
                text = str(block)
            elif block.get("type") in _MEDIA_BLOCK_TYPES:
                media_types.append(str(block.get("type")))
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
            "media_types": media_types,
            "content_sig": cur_content_sig,
        }
    if "field_tokens" not in cached or (
        "fields_sig" in cached and cached["fields_sig"] != cur_fields_sig
    ):
        fields = [message.type + (message.name or "")]
        if isinstance(message, AIMessage):
            if message.tool_calls:
                fields.append(json.dumps(message.tool_calls, ensure_ascii=False))
            extras = {k: v for k, v in message.additional_kwargs.items() if k in _FIELD_EXTRA_KEYS}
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
    media_tokens = 0
    if image_inputs:
        media_tokens = sum(
            estimate_image_tokens() for kind in cached.get("media_types", ())
            if kind in _IMAGE_BLOCK_TYPES
        )
    return 12 + sum(cached["content_tokens"]) + cached["field_tokens"] + media_tokens, cached["attachments"]


def replace_message[MessageT: BaseMessage](message: MessageT, **changes: Any) -> MessageT:
    """生成新的历史消息，并沿用与框架消息变更相同的估值规则。"""
    return reconcile_message(message.model_copy(update=changes), message)


def count_context_tokens(
    messages: Iterable[MessageLikeRepresentation],
    *,
    system_message: SystemMessage | None = None,
    tools: Sequence[BaseTool | dict[str, Any]] = (),
    image_inputs: bool = True,
) -> int:
    """为摘要与裁剪提供同一能力感知口径的独立计数器。"""
    return sum(estimate_context(
        messages, system_message=system_message, tools=tools, image_inputs=image_inputs,
    ).values())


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
        for key in ("content_tokens", "attachments", "media_types"):
            cached.pop(key, None)
    if fields_changed:
        cached.pop("field_tokens", None)
    return message.model_copy(update={"response_metadata": {**message.response_metadata, TEXT_TOKEN_CACHE: cached}})
