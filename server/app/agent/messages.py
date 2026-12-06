"""消息协议转换、展示预览和思考清理；不推断摘要覆盖边界。"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    ToolMessage,
    message_to_dict,
    messages_from_dict,
)

from app.agent.tokens import replace_message
from app.agent.images import load_image_data_url
from app.config import AppSettings
from app.logger import redact_log
from app.workspace import safe_join


REASONING_FIELDS = ("reasoning_content", "reasoning")
_REASONING_BLOCK_TYPES = frozenset({"thinking", "reasoning", "reasoning_content"})
_HIDDEN_BLOCK_TYPES = _REASONING_BLOCK_TYPES | {"redacted_thinking"}
_HIDDEN_FIELDS = frozenset((*REASONING_FIELDS, "protocol_reasoning"))
_DATA_URL_RE = re.compile(r"(data:[^;,\s]+;base64,)[A-Za-z0-9+/=]{16,}")


@dataclass
class TurnImageState:
    """单轮图片编码缓存，任务结束释放。"""

    workspace_dir: Path
    encoded: dict[tuple[str, int, int, str], tuple[str, str]] = field(default_factory=dict)
    input_images: list[dict[str, Any]] = field(default_factory=list)


TURN_IMAGE_STATE: ContextVar[TurnImageState | None] = ContextVar("turn_image_state", default=None)


def attachment_reference(ref: dict[str, Any]) -> str:
    """根据附件元数据提供原件与提取文本的阅读入口，不猜测图片内容。"""
    stored = ref["stored"]
    location = stored if stored.startswith(("http://", "https://")) else "/" + stored.lstrip("/")
    text = f"附件：{ref['filename']}，原件：{location}。"
    if ref.get("kind") == "image":
        text += "需要查看图片细节时，按原件路径调用 review。"
    elif ref.get("extracted_path"):
        text += f"提取全文：/{ref['extracted_path'].lstrip('/')}。"
    return text


def reference_images(content: str | list[str | dict[str, Any]]) -> str | list[str | dict[str, Any]]:
    """将图片替换为原件路径说明，供历史恢复和摘要共用。"""
    if isinstance(content, str):
        return content
    projected = content
    for index, block in enumerate(content):
        if isinstance(block, dict) and block.get("type") == "image":
            if projected is content:
                projected = list(content)
            ref = block["extras"]
            projected[index] = {"type": "text", "text": attachment_reference(ref), "extras": ref}
    return projected


def history_messages(messages: list[BaseMessage]) -> list[BaseMessage]:
    """新一轮开始时清理旧推理，并将历史图片转为原件引用。"""
    history: list[BaseMessage] = []
    for message in messages:
        if isinstance(message, AIMessage):
            message = strip_reasoning(message)
        content = reference_images(message.content)
        history.append(message if content is message.content else replace_message(message, content=content))
    return history


def restore_turn_images(
    messages: list[BaseMessage], input_images: Sequence[dict[str, Any]],
) -> list[BaseMessage]:
    """将摘要覆盖的本轮图片补回模型请求，保留历史快照中的原件引用。"""
    present = {
        block["extras"]["stored"]
        for message in messages if isinstance(message.content, list)
        for block in message.content
        if isinstance(block, dict) and block.get("type") == "image"
    }
    missing = [block for block in input_images if block["extras"]["stored"] not in present]
    if missing:
        # 摘要可能已覆盖本轮提问；仅为当前模型请求恢复原图，不改变历史快照。
        index = next(i for i in range(len(messages) - 1, -1, -1)
                     if isinstance(messages[i], HumanMessage))
        message = messages[index]
        content = (list(message.content) if isinstance(message.content, list)
                   else [{"type": "text", "text": message.content}])
        messages = list(messages)
        messages[index] = replace_message(message, content=[*content, *missing])
    return messages


async def encode_model_messages(
    messages: list[BaseMessage], *, workspace_root: Path, cfg: AppSettings,
) -> list[BaseMessage]:
    """编码已选定的图片并移除内部附件元数据，保留定稿文本和估值。"""
    state = TURN_IMAGE_STATE.get()
    prepared = messages
    for index, message in enumerate(messages):
        if isinstance(message.content, str):
            continue
        content = message.content
        for position, block in enumerate(message.content):
            if not isinstance(block, dict):
                continue
            if block.get("type") == "image":
                ref = block["extras"]
                stored = ref["stored"]
                if stored.startswith(("http://", "https://")):
                    encoded = {"type": "image", "url": stored}
                else:
                    path = (
                        safe_join(cfg.skills_dir, stored.removeprefix("skills/"))
                        if stored.startswith("skills/") else safe_join(workspace_root, stored)
                    )
                    data_url = await asyncio.to_thread(
                        load_image_data_url, path, mime=ref["mime"], sha256=ref.get("sha256"),
                        max_bytes=cfg.chat.max_attachment_bytes, cache=state,
                    )
                    encoded = {"type": "image", "base64": data_url.split(",", 1)[1], "mime_type": ref["mime"]}
            elif "extras" in block:
                encoded = {key: value for key, value in block.items() if key != "extras"}
            else:
                continue
            if content is message.content:
                content = list(content)
            content[position] = encoded
        if content is not message.content:
            if prepared is messages:
                prepared = list(messages)
            prepared[index] = message.model_copy(update={"content": content})
    return prepared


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


def dump_messages(messages: list[BaseMessage]) -> list[dict[str, Any]]:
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


def preview_args(
    name: str,
    args: dict[str, Any],
) -> dict[str, Any]:
    """为日志和前端保留原始参数结构，只截短长文本字段；Todo 清单保持完整。

    Args:
        name: 原始工具名称，用于选择 Todo 展示规则。
        args: 原始工具参数，不修改执行时使用的内容。

    Returns:
        可同时用于日志和进度事件的结构化参数预览。
    """

    def clean(value: Any) -> Any:
        """保留参数结构，仅截短长文本值。"""
        if isinstance(value, str):
            value = redact_log(redact_data_url(value))
            return value if name == "write_todos" or len(value) <= 300 else value[:300] + "…"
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
