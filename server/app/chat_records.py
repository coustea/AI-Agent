"""消息历史与附件的只读记录，供仓储、服务、上下文构建与工具共用。"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

ROLE_USER = "user"
ROLE_ASSISTANT = "assistant"
ROLE_TOOL = "tool"


@dataclass(frozen=True)
class AttachmentRecord:
    """一份已上传附件文件的只读元数据；位置由引用它的消息内容块决定。"""

    id: str
    filename: str
    kind: str
    mime: str
    size: int
    stored: str
    extracted_path: str | None = None
    text_length: int = 0
    extract_error: str | None = None


@dataclass(frozen=True)
class MessageRow:
    """一条消息事实行的只读快照，内容保持原始有序块结构。"""

    id: int
    turn_id: int
    role: str
    content_blocks: tuple[dict[str, Any], ...]
    thinking: str = ""
    tool_calls: tuple[dict[str, Any], ...] = ()
    tool_call_id: str = ""
    tool_name: str = ""
    status: str = "completed"
    run_id: str = ""
    created_at: datetime | None = None


@dataclass(frozen=True)
class MessageHistory:
    """一次加载得到的消息行与附件快照；两条查询即可完整还原本轮上下文。"""

    messages: tuple[MessageRow, ...]
    attachments: dict[str, AttachmentRecord]
    turn_id: int


def text_blocks(text: str) -> tuple[dict[str, Any], ...]:
    """把纯文本归一为内容块元组；空文本不产生块。"""
    cleaned = text.strip()
    return ({"type": "text", "text": cleaned},) if cleaned else ()


def blocks_text(blocks: Iterable[Mapping[str, Any]]) -> str:
    """按顺序拼接内容块中的文本块，用于标题、画像等只读文本场景。"""
    return "\n".join(
        str(block.get("text") or "")
        for block in blocks
        if block.get("type") == "text"
    )


def referenced_attachment_ids(blocks: Iterable[Mapping[str, Any]]) -> list[str]:
    """按内容块顺序收集被引用的附件 ID。"""
    return [
        str(block.get("attachment_id") or "")
        for block in blocks
        if block.get("type") in ("image", "file") and block.get("attachment_id")
    ]
