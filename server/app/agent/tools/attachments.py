"""会话已发送附件的定位与分页阅读工具。"""

from __future__ import annotations

import asyncio
import json
from dataclasses import asdict
from pathlib import Path

from langchain_core.tools import ToolException, tool

from app.agent.execution.contracts import require_run_context
from app.storage.documents import read_document_page
from app.storage.files import AttachmentMeta
from app.storage.workspace import ensure_single_link, safe_join


def _document_source(attachment_id: str) -> tuple[AttachmentMeta, Path]:
    """从本轮已发送附件快照定位工作区内的提取正文。"""
    ctx = require_run_context()
    if ctx.tools is None:
        raise ToolException("当前会话未启用附件查询")
    item = ctx.tools.attachments.get(attachment_id)
    if item is None:
        raise ToolException(f"当前会话已发送消息中不存在附件：{attachment_id}")
    if item.kind == "image":
        raise ToolException(f"请用 read_file 或 review 查看图片：/{item.stored}")
    if not item.extracted_path:
        reason = item.extract_error or "没有可读取的提取正文"
        raise ToolException(f"文档《{item.filename}》{reason}。原件：/{item.stored}")
    try:
        path = safe_join(ctx.principal.workspace_dir, item.extracted_path)
        ensure_single_link(path)
        if not path.is_file():
            raise ToolException(f"文档提取文件缺失：/{item.extracted_path}")
    except (ValueError, OSError) as exc:
        raise ToolException("无法在当前会话工作区定位文档正文") from exc
    return item, path


@tool("list_attachments")
async def list_attachments() -> str:
    """按发送顺序列出当前会话截至本轮的全部已发送附件，不依赖对话摘要。

    每条记录包含发送序号 send_index、用户消息序号 message_index、attachment_id、
    filename、kind 与可读工作区路径 path（有提取正文的文档指向提取文件，图片或无正文文档指向原件）。

    Returns:
        JSON 数组文本；无已发送附件时为空数组。
    """
    bridge = require_run_context().tools
    if bridge is None:
        raise ToolException("当前会话未启用附件查询")
    return json.dumps(
        [asdict(item) for item in await bridge.list_attachments()],
        ensure_ascii=False,
    )


@tool("read_document")
async def read_document(attachment_id: str, offset: int = 0) -> str:
    """按 8 KiB 分页顺序读取已发送文档的提取正文。

    首次只传附件 ID；续读时把上一页返回头部的 next_offset 原样传作 offset，直到为 null。
    只核对具体内容时可直接用 grep 或 read_file 读取列表返回的 path；图片使用 read_file 或 review。

    Returns:
        首行为 ``@@ next_offset=<int|null> | total_bytes=<int> @@`` 的纯文本，
        后续为原始正文；最后一页 next_offset 为 null。
    """
    item, path = _document_source(attachment_id)
    try:
        body, next_offset, total_bytes = await asyncio.to_thread(read_document_page, path, offset)
    except ValueError as exc:
        # 续读位置与编码错误由本模块给出固定中文原因，可直接回传给模型修正参数。
        raise ToolException(f"无法读取文档《{item.filename}》：{exc}") from exc
    except (OSError, OverflowError) as exc:
        raise ToolException(f"无法读取文档《{item.filename}》，请检查正文文件及续读位置。") from exc
    # 页头使用纯文本而非 JSON 包裹，避免换行/引号转义膨胀并保持单页结果低于驱逐阈值。
    next_value = "null" if next_offset is None else str(next_offset)
    return f"@@ next_offset={next_value} | total_bytes={total_bytes} @@\n{body}"
