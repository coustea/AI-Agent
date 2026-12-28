"""附件表数据库访问。"""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import delete
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models import Attachment


class AttachmentNotFoundError(Exception):
    """附件不存在或不属于当前会话。"""


async def find_attachment_by_hash(
    session: AsyncSession,
    *,
    user_id: str,
    conversation_id: str,
    sha256: str,
) -> Attachment | None:
    """按用户、会话和内容摘要查询附件。"""
    statement = (
        select(Attachment)
        .where(
            Attachment.user_id == user_id,
            Attachment.conversation_id == conversation_id,
            Attachment.sha256 == sha256,
        )
        .limit(1)
    )
    return (await session.exec(statement)).first()


async def get_attachment_for_user(
    session: AsyncSession,
    attachment_id: str,
    user_id: str,
) -> Attachment:
    """按用户归属读取附件。"""
    statement = select(Attachment).where(
        Attachment.id == attachment_id,
        Attachment.user_id == user_id,
    )
    attachment = (await session.exec(statement)).first()
    if attachment is None:
        raise AttachmentNotFoundError("附件不存在")
    return attachment


async def get_attachments_by_ids(
    session: AsyncSession,
    *,
    user_id: str,
    conversation_id: str,
    attachment_ids: Sequence[str],
) -> dict[str, Attachment]:
    """批量读取当前会话内的指定附件。"""
    unique_ids = list(dict.fromkeys(aid for aid in attachment_ids if aid))
    if not unique_ids:
        return {}
    rows = list((await session.exec(
        select(Attachment).where(
            Attachment.user_id == user_id,
            Attachment.conversation_id == conversation_id,
            col(Attachment.id).in_(unique_ids),
        )
    )).all())
    return {row.id: row for row in rows}


async def require_attachments(
    session: AsyncSession,
    *,
    user_id: str,
    conversation_id: str,
    attachment_ids: Sequence[str],
) -> dict[str, Attachment]:
    """校验并加载消息引用的当前会话附件。"""
    unique_ids = list(dict.fromkeys(aid for aid in attachment_ids if aid))
    attachments = await get_attachments_by_ids(
        session,
        user_id=user_id,
        conversation_id=conversation_id,
        attachment_ids=unique_ids,
    )
    if len(attachments) != len(unique_ids):
        raise AttachmentNotFoundError("附件不存在或不属于当前会话")
    return attachments


async def delete_conversation_attachments(
    session: AsyncSession,
    *,
    user_id: str,
    conversation_id: str,
) -> None:
    """删除会话关联的全部附件记录。"""
    await session.exec(delete(Attachment).where(
        Attachment.user_id == user_id,
        Attachment.conversation_id == conversation_id,
    ))
    await session.flush()
