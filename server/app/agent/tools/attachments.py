"""会话已发送附件的定位与分页阅读工具；直接读取本轮已加载快照，不再查询数据库。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from langchain_core.tools import ToolException, tool

from app.agent.execution.contracts import require_run_context
from app.chat_records import ROLE_USER, AttachmentRecord
from app.storage.documents import read_document_page
from app.storage.files import KIND_IMAGE
from app.storage.workspace import ensure_single_link, safe_join


def _document_source(attachment_id: str) -> tuple[AttachmentRecord, Path]:
    """从本轮已加载附件快照定位工作区内的提取正文。"""
    ctx = require_run_context()
    if ctx.history is None:
        raise ToolException("当前会话未启用附件查询")
    record = ctx.history.attachments.get(attachment_id)
    if record is None:
        raise ToolException(f"当前会话已发送消息中不存在附件：{attachment_id}")
    if record.kind == KIND_IMAGE:
        raise ToolException(f"请用 review 查看图片：/{record.stored}")
    if not record.extracted_path:
        reason = record.extract_error or "没有可读取的提取正文"
        raise ToolException(f"文档《{record.filename}》{reason}。原件：/{record.stored}")
    try:
        path = safe_join(ctx.principal.workspace_dir, record.extracted_path)
        ensure_single_link(path)
        if not path.is_file():
            raise ToolException(f"文档提取文件缺失：/{record.extracted_path}")
    except (ValueError, OSError) as exc:
        raise ToolException("无法在当前会话工作区定位文档正文") from exc
    return record, path


@tool("list_attachments")
async def list_attachments() -> str:
    """按发送顺序列出当前会话截至本轮的全部已发送附件，不依赖对话摘要。

    每条记录包含发送序号 send_index、用户消息序号 message_index、attachment_id、
    filename、kind 与可读工作区路径 path（有提取正文的文档指向提取文件，图片或无正文文档指向原件）。

    Returns:
        JSON 数组文本；无已发送附件时为空数组。
    """
    history = require_run_context().history
    if history is None:
        raise ToolException("当前会话未启用附件查询")
    mentions: list[dict[str, object]] = []
    send_index = 0
    message_index = 0
    for row in history.messages:
        if row.role != ROLE_USER:
            continue
        message_index += 1
        for block in row.content_blocks:
            if block.get("type") not in {"image", "file"}:
                continue
            attachment_id = str(block.get("attachment_id") or "")
            record = history.attachments.get(attachment_id)
            if record is None:
                continue
            send_index += 1
            mentions.append({
                "send_index": send_index,
                "message_index": message_index,
                "attachment_id": record.id,
                "filename": record.filename,
                "kind": record.kind,
                "path": "/" + (record.extracted_path or record.stored).lstrip("/"),
            })
    return json.dumps(mentions, ensure_ascii=False)


@tool("read_document")
async def read_document(attachment_id: str, offset: int = 0) -> str:
    """按 8 KiB 分页顺序读取已发送文档的提取正文。

    首次只传附件 ID；续读时把上一页返回头部的 next_offset 原样传作 offset，直到为 null。
    只核对具体内容时可直接用 grep 或 read_file 读取列表返回的 path；图片使用 review 查看。

    Returns:
        首行为 ``@@ next_offset=<int|null> | total_bytes=<int> @@`` 的纯文本，
        后续为原始正文；最后一页 next_offset 为 null。
    """
    record, path = _document_source(attachment_id)
    try:
        body, next_offset, total_bytes = await asyncio.to_thread(read_document_page, path, offset)
    except ValueError as exc:
        # 续读位置与编码错误由本模块给出固定中文原因，可直接回传给模型修正参数。
        raise ToolException(f"无法读取文档《{record.filename}》：{exc}") from exc
    except (OSError, OverflowError) as exc:
        raise ToolException(f"无法读取文档《{record.filename}》，请检查正文文件及续读位置。") from exc
    # 页头使用纯文本而非 JSON 包裹，避免换行/引号转义膨胀并保持单页结果低于驱逐阈值。
    next_value = "null" if next_offset is None else str(next_offset)
    return f"@@ next_offset={next_value} | total_bytes={total_bytes} @@\n{body}"
