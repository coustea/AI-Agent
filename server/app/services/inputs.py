"""Service 输入适配：把数据库附件实体映射为 Harness 附件元数据并构建用户消息。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from langchain_core.messages import HumanMessage

from app.agent.harness.context.input import AttachmentMeta, build_user_message as build_context_message
from app.models import Attachment


def to_attachment_meta(attachment: Attachment) -> AttachmentMeta:
    """把 ORM Attachment 转为 Harness 使用的纯数据元数据。"""
    return AttachmentMeta(
        attachment_id=attachment.id,
        filename=attachment.filename,
        kind=attachment.kind,
        mime=attachment.mime,
        stored=attachment.stored,
        sha256=attachment.sha256,
        extracted_path=attachment.extracted_path,
        text_length=attachment.text_length,
        extract_error=attachment.extract_error,
    )


async def build_user_message(
    content: list[dict[str, Any]],
    *,
    attachments: dict[str, Attachment],
    workspace_dir: Path,
    text_budget: int,
) -> HumanMessage:
    """把授权附件转换为元数据并委托 Harness 构建规范用户消息。"""
    metas = {aid: to_attachment_meta(item) for aid, item in attachments.items()}
    return await build_context_message(
        content,
        attachments=metas,
        workspace_dir=workspace_dir,
        text_budget=text_budget,
    )
