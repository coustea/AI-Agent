"""消息协议转换、快照规范化和思考清理；不推断摘要覆盖边界。"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    ToolMessage,
    message_to_dict,
    messages_from_dict,
)

from app.agent.harness.context.images import reference_images
from app.agent.harness.context.tokens import estimate_context, replace_message
from app.agent.runtime.contracts import ContextSnapshot
from app.core.logger import redact_log

REASONING_FIELDS = ("reasoning_content", "reasoning")
ANALYSIS_OPEN_TAG = "<attachment_analyses>"
ANALYSIS_CLOSE_TAG = "</attachment_analyses>"
_REASONING_BLOCK_TYPES = frozenset({"thinking", "reasoning", "reasoning_content"})
_HIDDEN_BLOCK_TYPES = _REASONING_BLOCK_TYPES | {"redacted_thinking"}
_HIDDEN_FIELDS = frozenset((*REASONING_FIELDS, "protocol_reasoning"))
_DATA_URL_RE = re.compile(r"(data:[^;,\s]+;base64,)[A-Za-z0-9+/=]{16,}")


def snapshot_messages(messages: Sequence[BaseMessage]) -> list[BaseMessage]:
    """在保存会话快照时清理跨轮推理，并将图片与局部文档片段幂等地转为稳定引用。"""
    snapshot: list[BaseMessage] = []
    for message in messages:
        current = strip_reasoning(message) if isinstance(message, AIMessage) else message
        content = reference_images(current.content)
        if content is not current.content:
            current = replace_message(current, content=content)
        snapshot.append(current)
    return snapshot


def build_snapshot(messages: Sequence[BaseMessage]) -> ContextSnapshot:
    """唯一负责快照归一化与文本估值：清理推理、折叠引用并生成不可变快照结果。"""
    normalized = snapshot_messages(messages)
    breakdown = estimate_context(normalized)
    return ContextSnapshot(
        messages=normalized,
        tokens=sum(breakdown.values()),
        breakdown=breakdown,
    )


def redact_data_url(text: str) -> str:
    """把内联 Base64 数据替换为占位符，避免日志与历史保留二进制正文。"""
    return _DATA_URL_RE.sub(r"\1[omitted]", text)


def strip_reasoning(message: AIMessage) -> AIMessage:
    """移除单条助手消息的推理字段，保留正文和工具调用。"""
    changes: dict[str, Any] = {}
    if not _HIDDEN_FIELDS.isdisjoint(message.additional_kwargs):
        changes["additional_kwargs"] = {
            key: value for key, value in message.additional_kwargs.items() if key not in _HIDDEN_FIELDS
        }
    if isinstance(message.content, list):
        content = [block for block in message.content if not (
            isinstance(block, dict) and block.get("type") in _HIDDEN_BLOCK_TYPES
        )]
        if len(content) != len(message.content):
            changes["content"] = content
    return replace_message(message, **changes) if changes else message


def project_reasoning(
    messages: Sequence[BaseMessage], identity: str,
) -> list[BaseMessage]:
    """按最近用户消息划定轮次，仅保留当前轮同源工具续写的推理。"""
    last_user = max((i for i, msg in enumerate(messages) if msg.type == "human"
                     and msg.additional_kwargs.get("lc_source") != "summarization"), default=-1)
    if last_user < 0:
        last_user = max((i for i, msg in enumerate(messages) if msg.type == "human"), default=-1)
    return [
        strip_reasoning(message)
        if isinstance(message, AIMessage) and not (
            identity and i > last_user >= 0 and message.tool_calls
            and message.response_metadata.get("model_source") == identity
        ) else message
        for i, message in enumerate(messages)
    ]


def extract_message_text(content: Any) -> str:
    """从 LangChain 消息或流式分片的 content 字段中提取纯文本（忽略思考块与非文本块）。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        # 正文提取只接纳字符串和 text 块，避免图片信息或推理块混进最终回答。
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text") or ""))
        return "".join(parts)
    return ""


def extract_reasoning_text(msg: BaseMessage) -> str:
    """从消息或分片的 `additional_kwargs` / 内容块中提取思考过程文本。"""
    # 扩展字段与内容块可能同时出现，优先使用扩展字段并直接返回，避免重复拼接思考。
    for key in REASONING_FIELDS:
        val = msg.additional_kwargs.get(key)
        if isinstance(val, str) and val:
            return val
    if isinstance(msg.content, list):
        parts: list[str] = []
        for block in msg.content:
            if isinstance(block, dict) and block.get("type") in _REASONING_BLOCK_TYPES:
                text = block.get("thinking") or block.get("reasoning") or block.get("text")
                if isinstance(text, str) and text:
                    parts.append(text)
        return "".join(parts)
    return ""


def dump_messages(messages: Sequence[BaseMessage]) -> list[dict[str, Any]]:
    """序列化已确认的原生上下文，保留协议字段与文本估值。"""
    return [message_to_dict(message) for message in messages]


class ContextDataError(ValueError):
    """原生上下文损坏，禁止通过空历史或纯文本继续运行。"""


def load_messages(raw: list[dict[str, Any]]) -> list[BaseMessage]:
    """严格恢复原生消息，损坏或工具关联不合法时直接报错。"""
    try:
        messages = messages_from_dict(raw)
        validate_messages(messages)
    except (ValueError, TypeError, KeyError) as exc:
        raise ContextDataError("会话上下文数据损坏，请修复后继续；历史与文件仍保留") from exc
    return messages


def validate_messages(messages: Sequence[BaseMessage]) -> None:
    """检查模型输入中的工具关联；不修补或删除损坏消息。"""
    pending: set[str] = set()
    seen: set[str] = set()
    for message in messages:
        if isinstance(message, ToolMessage):
            if message.tool_call_id not in pending:
                raise ValueError("上下文包含无对应调用或重复返回的工具结果")
            pending.remove(message.tool_call_id)
        else:
            if pending:
                raise ValueError("上下文的工具调用尚未完整返回")
            if isinstance(message, AIMessage):
                # 解析失败的调用不在 tool_calls 中；只检查配对会把残缺参数当作合法普通回答。
                if message.invalid_tool_calls:
                    raise ValueError("上下文包含无法解析的工具调用")
                for call in message.tool_calls:
                    call_id = call.get("id")
                    if not call_id or not call.get("name") or call_id in seen:
                        raise ValueError("上下文包含无效或重复的工具调用 ID")
                    pending.add(call_id)
                    seen.add(call_id)
    if pending:
        raise ValueError("上下文末尾存在未完成工具调用")


def compact_tool_args(args: dict[str, Any], *, text_limit: int | None) -> dict[str, Any]:
    """脱敏结构化参数，调用方决定日志、摘要或历史保留的单字段长度。"""
    def clean(value: Any) -> Any:
        """保留参数结构，仅截短长文本值。"""
        if isinstance(value, str):
            value = redact_log(value)
            return value if text_limit is None or len(value) <= text_limit else value[:text_limit] + "…"
        if isinstance(value, dict):
            return {
                key: "[redacted]" if str(key).lower().replace("-", "_") in {
                    "api_key", "apikey", "password", "passwd", "authorization", "access_token", "refresh_token", "secret", "token",
                } else clean(item)
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [clean(item) for item in value]
        return value

    return clean(args)
