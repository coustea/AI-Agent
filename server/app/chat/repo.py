"""Chat 数据库查询和写入；事务提交由 Service 决定。"""

from __future__ import annotations

from typing import Any

from sqlalchemy import delete
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.chat.schemas import STATUS_COMPLETED
from app.db import utcnow
from app.models import AgentRun, Attachment, Conversation, Message

ROLE_USER = "user"
ROLE_ASSISTANT = "assistant"


class ConversationNotFoundError(Exception):
    """会话不存在、已软删除或不属于当前用户异常。"""


class AttachmentNotFoundError(Exception):
    """附件不存在或不属于当前用户与会话异常。"""


async def create_conversation(session: AsyncSession, user_id: str, title: str = "") -> Conversation:
    """创建新会话记录。"""
    clean_title = (title.strip() or "新会话")[:200]
    now = utcnow()
    conversation = Conversation(user_id=user_id, title=clean_title, created_at=now, updated_at=now)
    session.add(conversation)
    await session.flush()
    return conversation


async def get_conversation(
    session: AsyncSession, conversation_id: str, user_id: str, *, lock: bool = False,
) -> Conversation:
    """按 ID 与归属用户查询未软删除的会话；不存在或无权访问时抛出 `ConversationNotFoundError`。"""
    statement = select(Conversation).where(
        Conversation.id == conversation_id,
        Conversation.user_id == user_id,
        col(Conversation.deleted_at).is_(None),
    )
    if lock:
        statement = statement.with_for_update().execution_options(populate_existing=True)
    conversation = (await session.exec(statement)).first()
    if conversation is None:
        raise ConversationNotFoundError("会话不存在")
    return conversation


async def list_conversations(
    session: AsyncSession, user_id: str, limit: int = 50
) -> list[Conversation]:
    """按最近活跃时间倒序列出当前用户的有效会话。

    Args:
        session: 当前数据库会话。
        user_id: 会话所属用户。
        limit: 路由已校验的返回数量上限。

    Returns:
        未软删除且属于当前用户的会话列表。
    """
    statement = (
        select(Conversation)
        .where(Conversation.user_id == user_id, col(Conversation.deleted_at).is_(None))
        .order_by(col(Conversation.updated_at).desc())
        .limit(limit)
    )
    return list((await session.exec(statement)).all())


async def rename_conversation(
    session: AsyncSession, conversation_id: str, user_id: str, title: str
) -> None:
    """重命名会话标题并刷新活跃时间。"""
    clean = title.strip()
    if not clean:
        raise ValueError("标题不能为空")
    conversation = await get_conversation(session, conversation_id, user_id)
    conversation.title = clean[:200]
    conversation.updated_at = utcnow()
    session.add(conversation)
    await session.flush()


async def get_active_run(session: AsyncSession, conversation_id: str) -> AgentRun | None:
    """查询占用会话的活动运行，调用方在同一事务中持有会话行锁。"""
    statement = select(AgentRun).where(AgentRun.active_key == conversation_id)
    return (await session.exec(statement)).first()


async def save_user_turn(
    session: AsyncSession,
    conversation: Conversation,
    *,
    content: list[dict[str, Any]],
    auto_title: str | None = None,
) -> Message:
    """保存用户内容块和唯一的重生成输入快照。"""
    now = utcnow()
    message = Message(
        conversation_id=conversation.id, role=ROLE_USER, content=content,
        status=STATUS_COMPLETED, created_at=now,
    )
    conversation.input_context = conversation.context_messages
    conversation.updated_at = now
    if auto_title:
        conversation.title = auto_title[:200]
    session.add(message)
    session.add(conversation)
    await session.flush()
    return message


async def list_messages(session: AsyncSession, conversation_id: str) -> list[Message]:
    """按数据库主键读取完整展示历史，不参与模型上下文恢复。"""
    statement = select(Message).where(Message.conversation_id == conversation_id).order_by(col(Message.id))
    return list((await session.exec(statement)).all())


async def get_last_user_message(session: AsyncSession, conversation_id: str) -> Message | None:
    """查询指定会话最后一条可见用户提问消息。"""
    statement = (
        select(Message)
        .where(
            Message.conversation_id == conversation_id,
            Message.role == ROLE_USER,
        )
        .order_by(col(Message.id).desc())
        .limit(1)
    )
    return (await session.exec(statement)).first()


async def delete_messages_after(session: AsyncSession, conversation_id: str, after_id: int) -> None:
    """删除重新生成成功后被替换的旧回答，由调用方提交事务。"""
    statement = delete(Message).where(Message.conversation_id == conversation_id, col(Message.id) > after_id)
    await session.exec(statement)
    await session.flush()


async def get_attachment_for_user(session: AsyncSession, attachment_id: str, user_id: str) -> Attachment:
    """按附件 ID 与用户归属查询附件，不匹配抛出 `AttachmentNotFoundError`。"""
    statement = select(Attachment).join(Conversation).where(
        Attachment.id == attachment_id, Conversation.user_id == user_id,
        col(Conversation.deleted_at).is_(None),
    )
    attachment = (await session.exec(statement)).first()
    if attachment is None:
        raise AttachmentNotFoundError("附件不存在")
    return attachment


async def find_attachments(
    session: AsyncSession,
    conversation_id: str,
    attachment_ids: list[str],
) -> list[Attachment]:
    """在已授权会话内查询附件，保留 ID 首次出现的顺序。"""
    unique_ids = list(dict.fromkeys(attachment_ids))
    if not unique_ids:
        return []
    statement = select(Attachment).where(
        col(Attachment.id).in_(unique_ids),
        Attachment.conversation_id == conversation_id,
    )
    rows = list((await session.exec(statement)).all())
    by_id = {row.id: row for row in rows}
    # SQL 的 IN 查询不保证顺序，按去重后的请求顺序重建列表，保持附件展示与处理顺序一致。
    return [by_id[aid] for aid in unique_ids if aid in by_id]


async def find_attachment_by_hash(
    session: AsyncSession, conversation_id: str, sha256: str
) -> Attachment | None:
    """按会话和内容摘要查询唯一附件，不跨会话复用。"""
    statement = select(Attachment).where(
        Attachment.conversation_id == conversation_id,
        Attachment.sha256 == sha256,
    )
    return (await session.exec(statement)).first()
