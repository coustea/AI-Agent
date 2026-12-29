"""会话表数据库访问。"""

from __future__ import annotations

from collections.abc import Sequence

from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.database import utcnow
from app.models import Conversation


class ConversationNotFoundError(Exception):
    """会话不存在或不属于当前用户。"""


async def create_conversation(session: AsyncSession, user_id: str) -> Conversation:
    """创建未命名会话并刷新主键。"""
    now = utcnow()
    conversation = Conversation(user_id=user_id, created_at=now, updated_at=now)
    session.add(conversation)
    await session.flush()
    return conversation


async def assert_conversation_access(
    session: AsyncSession,
    conversation_id: str,
    user_id: str,
) -> None:
    """仅查询主键列校验会话归属。"""
    statement = (
        select(Conversation.id)
        .where(
            Conversation.id == conversation_id,
            Conversation.user_id == user_id,
        )
        .limit(1)
    )
    if (await session.exec(statement)).first() is None:
        raise ConversationNotFoundError("会话不存在")


async def get_conversation(
    session: AsyncSession,
    conversation_id: str,
    user_id: str,
) -> Conversation:
    """按用户归属读取会话。"""
    statement = select(Conversation).where(
        Conversation.id == conversation_id,
        Conversation.user_id == user_id,
    )
    conversation = (await session.exec(statement)).first()
    if conversation is None:
        raise ConversationNotFoundError("会话不存在")
    return conversation


async def save_context_snapshot(
    session: AsyncSession,
    conversation_id: str,
    snapshot: dict[str, object],
) -> None:
    """把最新的上下文占用快照写入会话记录。"""
    conversation = await session.get(Conversation, conversation_id)
    if conversation is None:
        return
    conversation.context_snapshot = dict(snapshot)
    session.add(conversation)
    await session.flush()


async def list_conversations(
    session: AsyncSession,
    user_id: str,
    limit: int = 50,
) -> Sequence[Conversation]:
    """按最近活跃时间倒序读取用户的会话。"""
    statement = (
        select(Conversation)
        .where(Conversation.user_id == user_id)
        .order_by(col(Conversation.updated_at).desc())
        .limit(limit)
    )
    return (await session.exec(statement)).all()
