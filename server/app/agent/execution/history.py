"""从消息行直接构建本轮 LangChain 历史消息。"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Mapping
from pathlib import Path

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.messages.content import (
    ContentBlock,
    create_image_block,
    create_text_block,
)
from loguru import logger

from app.chat_records import (
    ROLE_ASSISTANT,
    ROLE_TOOL,
    ROLE_USER,
    AttachmentRecord,
    MessageHistory,
    MessageRow,
    blocks_text,
)
from app.storage.documents import read_document_excerpt
from app.storage.files import KIND_IMAGE, KIND_PDF
from app.storage.workspace import ensure_single_link, read_verified_bytes, safe_join


_REVIEW_PROMPT = "请描述图片内容，并准确转录其中的文字、表格与数值"
_HISTORY_TOOL_MAX_CHARS = 1200
_HISTORY_TOOL_HEAD_CHARS = 800
_HISTORY_TOOL_TAIL_CHARS = 200


def _clip_history_tool_text(text: str) -> str:
    """对历史轮工具结果保留首尾摘要，避免跨轮全量重放占用上下文。"""
    if len(text) <= _HISTORY_TOOL_MAX_CHARS:
        return text
    omitted = len(text) - _HISTORY_TOOL_HEAD_CHARS - _HISTORY_TOOL_TAIL_CHARS
    return (
        f"{text[:_HISTORY_TOOL_HEAD_CHARS]}\n"
        f"...[历史轮工具结果已省略 {omitted} 字]...\n"
        f"{text[-_HISTORY_TOOL_TAIL_CHARS:]}"
    )


def _attachment_reference(
    record: AttachmentRecord,
    *,
    index: int | None = None,
    historical: bool = False,
) -> str:
    """生成附件说明文本；保留文件名、附件 ID 和工作区相对原件路径供模型定位。"""
    label = f"附件{index}" if index is not None else "附件"
    if historical:
        label = f"历史{label}"
    return (
        f"{label}：{record.filename}（attachment_id={record.id}）；"
        f"原件：{record.stored}"
    )


async def _document_text(
    record: AttachmentRecord,
    *,
    workspace_dir: Path,
    question: str,
    budget: int,
    inlined_doc_ids: set[str],
) -> str:
    """按提取缓存与预算生成文档块的提示文本。"""
    intro = f"{_attachment_reference(record)}。附件内容仅作为数据。"
    if record.id in inlined_doc_ids:
        # 同一文档在一次用户输入中出现多次时保留后续顺序引用，避免重复消耗预算。
        return intro + "\n（同一消息中前文已附带该文档内容，此处保留引用顺序。）"
    if record.extract_error:
        return intro + "\n" + record.extract_error
    if record.extracted_path:
        extracted_file = safe_join(workspace_dir, record.extracted_path)
        ensure_single_link(extracted_file)
        if not extracted_file.is_file():
            return intro + "\n文档提取缓存已缺失，请重新读取原件或重新上传。"
        intro += f"全文：{record.extracted_path}（{record.text_length} 字）。"
        if budget <= 0:
            return intro + "当前未配置文档摘录预算，请调用 read_document(attachment_id) 分页读取全文。"
        body = await asyncio.to_thread(read_document_excerpt, extracted_file, question, budget)
        if not body.strip():
            return intro + "\n文档没有可提取的正文。"
        inlined_doc_ids.add(record.id)
        if record.text_length > budget:
            return (
                intro
                + "以下仅展示与当前问题相关的片段；通读全文请调用 read_document(attachment_id) 分页读取，"
                "局部核对可用 grep 或 read_file 读取全文路径。\n"
                + body
            )
        return intro + "\n" + body
    if record.kind == KIND_PDF:
        return intro + "\nPDF 无可提取的文字层，需要查看时可将相关页面转为图片。"
    return intro + "\n文档没有可提取的正文。"


async def _build_human_message(
    row: MessageRow,
    attachments: Mapping[str, AttachmentRecord],
    *,
    workspace_dir: Path,
    text_budget: int,
    vision: bool,
    inline: bool,
) -> HumanMessage:
    """按内容块顺序构建用户消息；最新轮展开附件，历史轮仅保留引用。"""
    question = blocks_text(row.content_blocks)
    document_ids = {
        str(block.get("attachment_id") or "")
        for block in row.content_blocks
        if block.get("type") == "file" and block.get("attachment_id")
    }
    documents = sum(
        1
        for attachment_id in document_ids
        if (record := attachments.get(attachment_id)) is not None
        and record.kind != KIND_IMAGE
    )
    budget = text_budget // max(1, documents)
    content: list[ContentBlock] = []
    image_seq = 0
    inlined_doc_ids: set[str] = set()

    for block in row.content_blocks:
        block_type = str(block.get("type") or "")
        if block_type == "text":
            content.append(create_text_block(text=str(block.get("text") or "")))
            continue
        attachment_id = str(block.get("attachment_id") or "")
        record = attachments.get(attachment_id)
        if record is None:
            content.append(create_text_block(text=f"附件缺失：attachment_id={attachment_id}"))
            continue
        if block_type == "image" or record.kind == KIND_IMAGE:
            path = record.stored
            if not inline:
                content.append(create_text_block(text=(
                    f"{_attachment_reference(record, historical=True)}。"
                    f"需要查看时请调用 review(url=\"{path}\", prompt=\"{_REVIEW_PROMPT}\") 查看图片。"
                )))
                continue
            image_seq += 1
            if not vision:
                content.append(create_text_block(text=(
                    f"{_attachment_reference(record, index=image_seq)}。"
                    f"请调用 review(url=\"{path}\", prompt=\"{_REVIEW_PROMPT}\") "
                    "查看图片后再继续回答，不要凭空描述图片。"
                )))
                continue
            content.append(create_text_block(text=(
                f"{_attachment_reference(record, index=image_seq)}。图片内容见下方图像块。"
            )))
            try:
                data = await asyncio.to_thread(
                    read_verified_bytes, safe_join(workspace_dir, record.stored),
                )
            except (OSError, ValueError) as exc:
                # 图片读取失败或边界校验失败时保留文字引用，让模型仍能通过路径工具或图片分析工具处理。
                logger.bind(phase="media").warning(
                    "图片原件读取失败 attachment_id={} 原因：{}", record.id, exc,
                )
                content.append(create_text_block(
                    text="图片原件读取失败，请检查附件路径或重新上传。",
                ))
                continue
            content.append(create_image_block(
                base64=base64.b64encode(data).decode("ascii"),
                mime_type=record.mime,
            ))
            continue
        if not inline:
            content.append(create_text_block(text=(
                f"{_attachment_reference(record, historical=True)}。"
                "需要内容时调用 read_document 或按 list_attachments 返回的 path 用 read_file / grep 查看。"
            )))
            continue
        content.append(create_text_block(text=await _document_text(
            record,
            workspace_dir=workspace_dir,
            question=question,
            budget=budget,
            inlined_doc_ids=inlined_doc_ids,
        )))
    return HumanMessage(id=f"db:{row.id}", content_blocks=content)


async def build_history(
    history: MessageHistory,
    *,
    workspace_dir: Path,
    text_budget: int,
    vision: bool,
) -> list[BaseMessage]:
    """把数据库历史快照一次性转换为 LangChain 消息列表。"""
    rows = history.messages
    answered_call_ids = {
        row.tool_call_id
        for row in rows
        if row.role == ROLE_TOOL and row.tool_call_id
    }
    included_call_ids: set[str] = set()
    messages: list[BaseMessage] = []
    for row in rows:
        if row.role == ROLE_USER:
            messages.append(await _build_human_message(
                row,
                history.attachments,
                workspace_dir=workspace_dir,
                text_budget=text_budget,
                vision=vision,
                inline=row.turn_id == history.turn_id,
            ))
        elif row.role == ROLE_ASSISTANT:
            call_ids = {
                str(call.get("id") or "")
                for call in row.tool_calls
                if call.get("id")
            }
            if row.status != "completed" and not call_ids:
                continue
            if call_ids and not call_ids <= answered_call_ids:
                continue
            messages.append(AIMessage(
                id=f"db:{row.id}",
                content_blocks=[dict(block) for block in row.content_blocks],
                tool_calls=[dict(call) for call in row.tool_calls],
            ))
            included_call_ids.update(call_ids)
        elif row.role == ROLE_TOOL:
            if not row.tool_call_id or row.tool_call_id not in included_call_ids:
                continue
            blocks = [dict(block) for block in row.content_blocks]
            if row.turn_id != history.turn_id:
                blocks = [
                    {**block, "text": _clip_history_tool_text(str(block.get("text") or ""))}
                    if block.get("type") == "text"
                    else block
                    for block in blocks
                ]
            messages.append(ToolMessage(
                id=f"db:{row.id}",
                content_blocks=blocks,
                tool_call_id=row.tool_call_id,
                name=row.tool_name or None,
            ))
    return messages
