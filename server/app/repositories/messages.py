"""轮次与消息表数据库访问。"""

from __future__ import annotations

from sqlalchemy import delete
from sqlalchemy.orm import load_only
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.chat_records import (
    ROLE_ASSISTANT,
    ROLE_TOOL,
    ROLE_USER,
    MessageRow,
)
from app.models import ConversationTurn, Message

# Agent 上下文构建不读取 thinking，显式列清单避免加载 MySQL LONGTEXT 列。
_AGENT_MESSAGE_COLUMNS = (
    Message.id,
    Message.turn_id,
    Message.role,
    Message.content_blocks,
    Message.tool_calls,
    Message.tool_call_id,
    Message.tool_name,
    Message.status,
    Message.run_id,
    Message.created_at,
)


class TurnNotFoundError(Exception):
    """轮次不存在或不属于当前用户与会话。"""


def _message_row(row: Message, *, include_thinking: bool = True) -> MessageRow:
    """将消息实体复制为脱离会话的只读数据行，可按查询路径跳过未加载的 thinking。"""
    assert row.id is not None
    return MessageRow(
        id=int(row.id),
        turn_id=row.turn_id,
        role=row.role,
        content_blocks=tuple(dict(block) for block in row.content_blocks),
        thinking=row.thinking if include_thinking else "",
        tool_calls=tuple(dict(call) for call in row.tool_calls),
        tool_call_id=row.tool_call_id,
        tool_name=row.tool_name,
        status=row.status,
        run_id=row.run_id,
        created_at=row.created_at,
    )


async def get_turn(
    session: AsyncSession,
    *,
    user_id: str,
    conversation_id: str,
    turn_id: int,
) -> ConversationTurn:
    """按用户、会话和轮次查询轮次并加行锁。"""
    turn = (await session.exec(
        select(ConversationTurn)
        .where(
            ConversationTurn.id == turn_id,
            ConversationTurn.user_id == user_id,
            ConversationTurn.conversation_id == conversation_id,
        )
        .with_for_update()
    )).first()
    if turn is None:
        raise TurnNotFoundError("轮次不存在")
    return turn


async def has_user_message(
    session: AsyncSession,
    *,
    user_id: str,
    conversation_id: str,
    turn_id: int,
) -> bool:
    """判断轮次是否已经写入用户消息。"""
    row = (await session.exec(
        select(Message.id).where(
            Message.user_id == user_id,
            Message.conversation_id == conversation_id,
            Message.turn_id == turn_id,
            Message.role == ROLE_USER,
        ).limit(1)
    )).first()
    return row is not None


async def latest_assistant_in_turn(
    session: AsyncSession,
    *,
    user_id: str,
    conversation_id: str,
    turn_id: int,
) -> Message | None:
    """读取目标轮次按创建时间最后写入的助手消息。"""
    statement = (
        select(Message)
        .where(
            Message.user_id == user_id,
            Message.conversation_id == conversation_id,
            Message.turn_id == turn_id,
            Message.role == ROLE_ASSISTANT,
        )
        .order_by(col(Message.created_at).desc(), col(Message.id).desc())
        .limit(1)
    )
    return (await session.exec(statement)).first()


async def delete_generated_messages(
    session: AsyncSession,
    *,
    user_id: str,
    conversation_id: str,
    turn_id: int,
) -> None:
    """删除轮次中除用户消息以外的全部生成内容。"""
    await session.exec(delete(Message).where(
        Message.user_id == user_id,
        Message.conversation_id == conversation_id,
        Message.turn_id == turn_id,
        Message.role != ROLE_USER,
    ))
    await session.flush()


async def delete_conversation_messages(
    session: AsyncSession,
    *,
    user_id: str,
    conversation_id: str,
) -> None:
    """删除会话全部消息与轮次。"""
    await session.exec(delete(Message).where(
        Message.user_id == user_id,
        Message.conversation_id == conversation_id,
    ))
    await session.exec(delete(ConversationTurn).where(
        ConversationTurn.user_id == user_id,
        ConversationTurn.conversation_id == conversation_id,
    ))
    await session.flush()


async def latest_sent_turn_id(
    session: AsyncSession,
    *,
    user_id: str,
    conversation_id: str,
) -> int | None:
    """读取会话按创建时间最后发送的用户消息所在轮次。"""
    value = (await session.exec(
        select(Message.turn_id)
        .where(
            Message.user_id == user_id,
            Message.conversation_id == conversation_id,
            Message.role == ROLE_USER,
        )
        .order_by(col(Message.created_at).desc(), col(Message.id).desc())
        .limit(1)
    )).first()
    return int(value) if value is not None else None


async def load_agent_history_rows(
    session: AsyncSession,
    *,
    user_id: str,
    conversation_id: str,
    max_turn_id: int,
) -> tuple[MessageRow, ...]:
    """按创建时间与行 ID 顺序读取 Agent 历史只读行，排除 LONGTEXT thinking 列。"""
    statement = (
        select(Message)
        .options(load_only(*_AGENT_MESSAGE_COLUMNS))
        .where(
            Message.user_id == user_id,
            Message.conversation_id == conversation_id,
            col(Message.turn_id) <= max_turn_id,
        )
        .order_by(col(Message.created_at), col(Message.id))
    )
    rows = list((await session.exec(statement)).all())
    return tuple(_message_row(row, include_thinking=False) for row in rows)


async def load_history_message_rows(
    session: AsyncSession,
    *,
    user_id: str,
    conversation_id: str,
    max_turn_id: int,
) -> tuple[MessageRow, ...]:
    """按创建时间与行 ID 顺序读取含 thinking 的历史只读行，供前端消息列表使用。"""
    statement = (
        select(Message)
        .where(
            Message.user_id == user_id,
            Message.conversation_id == conversation_id,
            col(Message.turn_id) <= max_turn_id,
        )
        .order_by(col(Message.created_at), col(Message.id))
    )
    rows = list((await session.exec(statement)).all())
    return tuple(_message_row(row) for row in rows)


async def list_run_messages(
    session: AsyncSession,
    *,
    user_id: str,
    conversation_id: str,
    run_id: str,
) -> list[Message]:
    """读取运行已写入的助手与工具消息，供终态回执补齐。"""
    statement = (
        select(Message)
        .where(
            Message.user_id == user_id,
            Message.conversation_id == conversation_id,
            Message.run_id == run_id,
            col(Message.role).in_([ROLE_ASSISTANT, ROLE_TOOL]),
        )
        .order_by(col(Message.created_at), col(Message.id))
    )
    return list((await session.exec(statement)).all())


async def list_profile_source_messages(
    session: AsyncSession,
    user_id: str,
    *,
    after_id: int,
    limit: int = 120,
) -> list[MessageRow]:
    """读取用户某条消息之后的已完成对话消息，供画像增量抽取并排除 thinking 列。"""
    statement = (
        select(Message)
        .options(load_only(*_AGENT_MESSAGE_COLUMNS))
        .where(
            Message.user_id == user_id,
            col(Message.id) > after_id,
            col(Message.role).in_([ROLE_USER, ROLE_ASSISTANT]),
            Message.status == "completed",
        )
        .order_by(col(Message.id).desc())
        .limit(limit)
    )
    rows = list((await session.exec(statement)).all())
    return [_message_row(row, include_thinking=False) for row in reversed(rows)]
