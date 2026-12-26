"""Chat 唯一数据库访问层：会话、轮次、消息、运行与附件。"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from sqlalchemy import and_, delete, update
from sqlalchemy.orm import load_only
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.chat_records import (
    ROLE_ASSISTANT,
    ROLE_TOOL,
    ROLE_USER,
    AttachmentRecord,
    MessageHistory,
    MessageRow,
    blocks_text,
    text_blocks,
)
from app.core.database import utcnow
from app.models import (
    AgentRun,
    Attachment,
    Conversation,
    ConversationTurn,
    Message,
)

ACTIVE_RUN_STATUSES = ("queued", "running")


class ConversationNotFoundError(Exception):
    """会话不存在或不属于当前用户。"""


class TurnNotFoundError(Exception):
    """轮次不存在或不属于当前用户与会话。"""


class RunConflictError(Exception):
    """同一轮次已经存在活动运行。"""


class AttachmentNotFoundError(Exception):
    """附件不存在或不属于当前会话。"""


class RegenerateUnavailableError(Exception):
    """会话缺少可重新生成或继续执行的目标轮次。"""


def _message_row(row: Message) -> MessageRow:
    """将消息实体复制为纯数据行，保持内容块与工具调用原样。"""
    assert row.id is not None
    return MessageRow(
        id=int(row.id),
        turn_id=row.turn_id,
        role=row.role,
        content_blocks=tuple(dict(block) for block in row.content_blocks),
        thinking=row.thinking,
        tool_calls=tuple(dict(call) for call in row.tool_calls),
        tool_call_id=row.tool_call_id,
        tool_name=row.tool_name,
        status=row.status,
        run_id=row.run_id,
        created_at=row.created_at,
    )


def _attachment_record(row: Attachment) -> AttachmentRecord:
    """将附件行复制为脱离会话的只读记录。"""
    return AttachmentRecord(
        id=row.id,
        filename=row.filename,
        kind=row.kind,
        mime=row.mime,
        size=row.size,
        stored=row.stored_path,
        extracted_path=row.extracted_path or None,
        text_length=row.text_length,
        extract_error=row.extract_error or None,
    )


async def create_conversation(session: AsyncSession, user_id: str) -> Conversation:
    """创建未命名会话；首轮提问自动生成标题或通过重命名接口设置。"""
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
    """仅查询主键列校验会话归属，避免读取整行会话数据。"""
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
    """按归属查询会话。"""
    statement = select(Conversation).where(
        Conversation.id == conversation_id,
        Conversation.user_id == user_id,
    )
    conversation = (await session.exec(statement)).first()
    if conversation is None:
        raise ConversationNotFoundError("会话不存在")
    return conversation


async def delete_conversation(
    session: AsyncSession, conversation_id: str, user_id: str,
) -> None:
    """删除会话及其全部关联记录。"""
    conversation = await get_conversation(session, conversation_id, user_id)
    await session.exec(delete(AgentRun).where(
        AgentRun.user_id == user_id, AgentRun.conversation_id == conversation_id,
    ))
    await session.exec(delete(Message).where(
        Message.user_id == user_id, Message.conversation_id == conversation_id,
    ))
    await session.exec(delete(Attachment).where(
        Attachment.user_id == user_id, Attachment.conversation_id == conversation_id,
    ))
    await session.exec(delete(ConversationTurn).where(
        ConversationTurn.user_id == user_id,
        ConversationTurn.conversation_id == conversation_id,
    ))
    await session.delete(conversation)
    await session.flush()


async def rename_conversation(
    session: AsyncSession, conversation_id: str, user_id: str, title: str,
) -> None:
    """校验归属后更新会话标题与活跃时间。"""
    conversation = await get_conversation(session, conversation_id, user_id)
    conversation.title = title
    conversation.updated_at = utcnow()
    session.add(conversation)
    await session.flush()


async def list_conversations(
    session: AsyncSession, user_id: str, limit: int = 50
) -> Sequence[tuple[Conversation, AgentRun | None]]:
    """按最近活跃时间读取会话，并附带未结束的运行摘要。"""
    statement = (
        select(Conversation, AgentRun)
        .outerjoin(AgentRun, and_(
            AgentRun.status.in_(ACTIVE_RUN_STATUSES),
            AgentRun.user_id == Conversation.user_id,
            AgentRun.conversation_id == Conversation.id,
        ))
        .options(load_only(AgentRun.id, AgentRun.status, AgentRun.action, AgentRun.created_at, AgentRun.turn_id))
        .where(Conversation.user_id == user_id)
        .order_by(col(Conversation.updated_at).desc())
        .limit(limit)
    )
    return (await session.exec(statement)).all()


async def list_active_runs(session: AsyncSession, user_id: str) -> list[AgentRun]:
    """读取用户订阅状态流时所需的活跃运行快照。"""
    statement = select(AgentRun).where(
        AgentRun.user_id == user_id,
        col(AgentRun.status).in_(ACTIVE_RUN_STATUSES),
    ).options(load_only(
        AgentRun.id, AgentRun.conversation_id, AgentRun.turn_id, AgentRun.status,
        AgentRun.action, AgentRun.created_at, AgentRun.error, AgentRun.error_code,
    ))
    return list((await session.exec(statement)).all())


async def get_owned_run(session: AsyncSession, user_id: str, run_id: str) -> AgentRun:
    """查询归属当前用户的运行记录。"""
    statement = select(AgentRun).where(
        AgentRun.id == run_id,
        AgentRun.user_id == user_id,
    )
    run = (await session.exec(statement)).first()
    if run is None:
        raise ConversationNotFoundError("运行不存在")
    return run


async def find_run_errors(
    session: AsyncSession, run_ids: Sequence[str],
) -> dict[str, tuple[str, str]]:
    """批量读取运行终态错误文本与错误码，供历史失败消息恢复错误卡片。"""
    unique_ids = list(dict.fromkeys(rid for rid in run_ids if rid))
    if not unique_ids:
        return {}
    statement = select(AgentRun.id, AgentRun.error, AgentRun.error_code).where(
        col(AgentRun.id).in_(unique_ids)
    )
    rows = (await session.exec(statement)).all()
    return {
        run_id: (error, error_code)
        for run_id, error, error_code in rows
        if error or error_code
    }


async def create_turn(
    session: AsyncSession, *, user_id: str, conversation_id: str,
) -> ConversationTurn:
    """为当前用户会话创建新的轮次。"""
    turn = ConversationTurn(
        user_id=user_id,
        conversation_id=conversation_id,
        created_at=utcnow(),
    )
    session.add(turn)
    await session.flush()
    return turn


async def get_turn(
    session: AsyncSession,
    *,
    user_id: str,
    conversation_id: str,
    turn_id: int,
    for_update: bool = False,
) -> ConversationTurn:
    """按用户、会话和轮次查询轮次，可按需加行锁。"""
    statement = select(ConversationTurn).where(
        ConversationTurn.id == turn_id,
        ConversationTurn.user_id == user_id,
        ConversationTurn.conversation_id == conversation_id,
    )
    if for_update:
        statement = statement.with_for_update()
    turn = (await session.exec(statement)).first()
    if turn is None:
        raise TurnNotFoundError("轮次不存在")
    return turn


async def _has_user_message(
    session: AsyncSession, *, user_id: str, conversation_id: str, turn_id: int,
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


async def _has_active_run_for_turn(
    session: AsyncSession, *, user_id: str, conversation_id: str, turn_id: int,
) -> bool:
    """判断同一轮次是否已有排队或执行中的运行。"""
    row = (await session.exec(
        select(AgentRun.id).where(
            AgentRun.user_id == user_id,
            AgentRun.conversation_id == conversation_id,
            AgentRun.turn_id == turn_id,
            col(AgentRun.status).in_(ACTIVE_RUN_STATUSES),
        ).limit(1)
    )).first()
    return row is not None


async def _latest_assistant_in_turn(
    session: AsyncSession, *, user_id: str, conversation_id: str, turn_id: int,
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


async def _assert_attachments(
    session: AsyncSession,
    *,
    user_id: str,
    conversation_id: str,
    attachment_ids: Sequence[str],
) -> dict[str, Attachment]:
    """校验并加载消息内容块引用的当前会话附件。"""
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
    by_id = {row.id: row for row in rows}
    if len(by_id) != len(unique_ids):
        raise AttachmentNotFoundError("附件不存在或不属于当前会话")
    return by_id


def _referenced_attachment_ids(content_blocks: Sequence[dict[str, Any]]) -> list[str]:
    """按内容块顺序收集被引用的附件 ID。"""
    return [
        str(block.get("attachment_id") or "")
        for block in content_blocks
        if block.get("type") in ("image", "file") and block.get("attachment_id")
    ]


async def create_send_run(
    session: AsyncSession,
    *,
    user_id: str,
    conversation_id: str,
    content_blocks: Sequence[dict[str, Any]],
) -> AgentRun:
    """发送提问：建轮次、写用户消息内容块并创建运行。"""
    conversation = await get_conversation(session, conversation_id, user_id)
    now = utcnow()
    attachment_ids = _referenced_attachment_ids(content_blocks)
    attachments = await _assert_attachments(
        session,
        user_id=user_id,
        conversation_id=conversation_id,
        attachment_ids=attachment_ids,
    )
    turn = await create_turn(session, user_id=user_id, conversation_id=conversation_id)
    assert turn.id is not None
    run = AgentRun(
        user_id=user_id,
        conversation_id=conversation_id,
        turn_id=turn.id,
        action="send",
        created_at=now,
    )
    session.add(run)
    await session.flush()
    session.add(Message(
        user_id=user_id,
        conversation_id=conversation_id,
        turn_id=turn.id,
        run_id=run.id,
        role=ROLE_USER,
        content_blocks=[dict(block) for block in content_blocks],
        tool_calls=[],
        status="completed",
        created_at=now,
    ))
    await session.flush()
    if not conversation.title.strip():
        excerpt = re.sub(r"\s+", " ", blocks_text(content_blocks)).strip()[:160]
        first_name = attachments[attachment_ids[0]].filename if attachment_ids else ""
        title_seed = excerpt or first_name
        if title_seed:
            conversation.title = title_seed[:20]
    conversation.updated_at = now
    session.add(conversation)
    await session.flush()
    return run


async def create_regenerate_run(
    session: AsyncSession,
    *,
    user_id: str,
    conversation_id: str,
    turn_id: int,
) -> AgentRun:
    """重新生成：删除目标轮非用户消息并以同一提问创建新运行。"""
    conversation = await get_conversation(session, conversation_id, user_id)
    turn = await get_turn(
        session, user_id=user_id, conversation_id=conversation_id,
        turn_id=turn_id, for_update=True,
    )
    assert turn.id is not None
    if not await _has_user_message(
        session, user_id=user_id, conversation_id=conversation_id, turn_id=turn.id,
    ):
        raise RegenerateUnavailableError("该轮次缺少可继续执行的提问记录")
    if await _has_active_run_for_turn(
        session, user_id=user_id, conversation_id=conversation_id, turn_id=turn.id,
    ):
        raise RunConflictError("该轮次正在运行")
    await session.exec(delete(Message).where(
        Message.user_id == user_id,
        Message.conversation_id == conversation_id,
        Message.turn_id == turn.id,
        Message.role != ROLE_USER,
    ))
    await session.flush()
    now = utcnow()
    run = AgentRun(
        user_id=user_id,
        conversation_id=conversation_id,
        turn_id=turn.id,
        action="regenerate",
        created_at=now,
    )
    session.add(run)
    conversation.updated_at = now
    session.add(conversation)
    await session.flush()
    return run


async def create_resume_run(
    session: AsyncSession,
    *,
    user_id: str,
    conversation_id: str,
    turn_id: int,
) -> AgentRun:
    """从数据库未完成的工具调用链继续目标轮运行。"""
    conversation = await get_conversation(session, conversation_id, user_id)
    turn = await get_turn(
        session, user_id=user_id, conversation_id=conversation_id,
        turn_id=turn_id, for_update=True,
    )
    assert turn.id is not None
    if not await _has_user_message(
        session, user_id=user_id, conversation_id=conversation_id, turn_id=turn.id,
    ):
        raise RegenerateUnavailableError("该轮次缺少可继续执行的提问记录")
    if await _has_active_run_for_turn(
        session, user_id=user_id, conversation_id=conversation_id, turn_id=turn.id,
    ):
        raise RunConflictError("该轮次正在运行")
    last_answer = await _latest_assistant_in_turn(
        session, user_id=user_id, conversation_id=conversation_id, turn_id=turn.id,
    )
    if last_answer is not None and last_answer.status == "completed":
        raise RegenerateUnavailableError("该轮对话已完成，请使用重新生成")
    now = utcnow()
    run = AgentRun(
        user_id=user_id,
        conversation_id=conversation_id,
        turn_id=turn.id,
        action="resume",
        created_at=now,
    )
    session.add(run)
    conversation.updated_at = now
    session.add(conversation)
    await session.flush()
    return run


async def load_history(
    session: AsyncSession,
    *,
    user_id: str,
    conversation_id: str,
    max_turn_id: int,
) -> MessageHistory:
    """按创建时间与行 ID 顺序读取消息，并一次加载内容块引用的附件记录。"""
    message_rows = tuple(
        _message_row(row)
        for row in (await session.exec(
            select(Message)
            .where(
                Message.user_id == user_id,
                Message.conversation_id == conversation_id,
                col(Message.turn_id) <= max_turn_id,
            )
            .order_by(col(Message.created_at), col(Message.id))
        )).all()
    )
    attachment_ids = {
        attachment_id
        for message in message_rows
        for attachment_id in _referenced_attachment_ids(message.content_blocks)
    }
    attachments: dict[str, AttachmentRecord] = {}
    if attachment_ids:
        attachment_rows = (await session.exec(
            select(Attachment).where(
                Attachment.user_id == user_id,
                Attachment.conversation_id == conversation_id,
                col(Attachment.id).in_(attachment_ids),
            )
        )).all()
        attachments = {row.id: _attachment_record(row) for row in attachment_rows}
    return MessageHistory(
        messages=message_rows,
        attachments=attachments,
        turn_id=max_turn_id,
    )


async def latest_sent_turn_id(
    session: AsyncSession, *, user_id: str, conversation_id: str,
) -> int | None:
    """读取当前用户会话按创建时间最后发送的用户消息所在轮次 ID。"""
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


async def load_latest_history(
    session: AsyncSession, *, user_id: str, conversation_id: str,
) -> MessageHistory:
    """读取会话截至最新已发送轮次的完整消息历史。"""
    turn_id = await latest_sent_turn_id(
        session, user_id=user_id, conversation_id=conversation_id,
    )
    if turn_id is None:
        return MessageHistory(messages=(), attachments={}, turn_id=0)
    return await load_history(
        session, user_id=user_id, conversation_id=conversation_id,
        max_turn_id=turn_id,
    )


async def claim_run(
    session: AsyncSession, run_id: str,
) -> tuple[AgentRun, MessageHistory] | None:
    """领取待执行运行并读取截至本轮的消息与附件快照。"""
    run = (await session.exec(
        select(AgentRun).where(AgentRun.id == run_id)
    )).first()
    if run is None or run.status not in ACTIVE_RUN_STATUSES:
        return None
    await get_turn(
        session, user_id=run.user_id, conversation_id=run.conversation_id,
        turn_id=run.turn_id,
    )
    run.status = "running"
    session.add(run)
    await session.flush()
    history = await load_history(
        session,
        user_id=run.user_id,
        conversation_id=run.conversation_id,
        max_turn_id=run.turn_id,
    )
    return run, history


async def append_message(
    session: AsyncSession,
    *,
    user_id: str,
    conversation_id: str,
    turn_id: int,
    run_id: str,
    role: str,
    content_blocks: Sequence[dict[str, Any]],
    thinking: str = "",
    tool_calls: Sequence[dict[str, Any]] = (),
    tool_call_id: str = "",
    tool_name: str = "",
    status: str = "completed",
) -> int:
    """追加一条已完成消息并返回消息 ID；调用方负责在独立短事务中提交。"""
    row = Message(
        user_id=user_id,
        conversation_id=conversation_id,
        turn_id=turn_id,
        run_id=run_id,
        role=role,
        content_blocks=[dict(block) for block in content_blocks],
        thinking=thinking,
        tool_calls=[dict(call) for call in tool_calls],
        tool_call_id=tool_call_id,
        tool_name=tool_name,
        status=status,
        created_at=utcnow(),
    )
    session.add(row)
    await session.flush()
    assert row.id is not None
    return int(row.id)


async def _complete_pending_tool_calls(
    session: AsyncSession, run: AgentRun,
) -> None:
    """为本轮未得到结果的工具调用补写占位回执，保证历史中的调用链自洽。"""
    rows = list((await session.exec(
        select(Message)
        .where(
            Message.user_id == run.user_id,
            Message.conversation_id == run.conversation_id,
            Message.run_id == run.id,
            col(Message.role).in_([ROLE_ASSISTANT, ROLE_TOOL]),
        )
        .order_by(col(Message.created_at), col(Message.id))
    )).all())
    answered = {
        row.tool_call_id
        for row in rows
        if row.role == ROLE_TOOL and row.tool_call_id
    }
    now = utcnow()
    for row in rows:
        if row.role != ROLE_ASSISTANT:
            continue
        for call in row.tool_calls:
            call_id = str(call.get("id") or "")
            if not call_id or call_id in answered:
                continue
            session.add(Message(
                user_id=run.user_id,
                conversation_id=run.conversation_id,
                turn_id=run.turn_id,
                run_id=run.id,
                role=ROLE_TOOL,
                content_blocks=[{
                    "type": "text",
                    "text": "工具调用未完成（本轮已取消或失败），未执行。",
                }],
                tool_calls=[],
                tool_call_id=call_id,
                tool_name=str(call.get("name") or ""),
                status="interrupted",
                created_at=now,
            ))
            answered.add(call_id)
    await session.flush()


async def finalize_run(
    session: AsyncSession,
    run_id: str,
    *,
    status: str,
    error: str,
    error_code: str = "",
    fallback_text: str | None = None,
) -> tuple[AgentRun | None, bool]:
    """写入唯一终态，补齐未完成工具回执并返回运行与是否真正完成转移。"""
    run = (await session.exec(
        select(AgentRun).where(AgentRun.id == run_id)
    )).first()
    if run is None:
        return None, False
    if run.status not in ACTIVE_RUN_STATUSES:
        return run, False
    if status != "completed":
        await _complete_pending_tool_calls(session, run)
    if fallback_text is not None:
        session.add(Message(
            user_id=run.user_id,
            conversation_id=run.conversation_id,
            turn_id=run.turn_id,
            run_id=run.id,
            role=ROLE_ASSISTANT,
            content_blocks=[dict(block) for block in text_blocks(fallback_text)],
            tool_calls=[],
            status=status,
            created_at=utcnow(),
        ))
    run.status = status
    run.error = error
    run.error_code = error_code
    run.finished_at = utcnow()
    session.add(run)
    await session.flush()
    return run, True


async def mark_orphaned_runs_interrupted(session: AsyncSession) -> int:
    """服务启动时结束上次进程遗留的未完成运行，不重放任何命令。"""
    result = await session.exec(
        update(AgentRun)
        .where(col(AgentRun.status).in_(ACTIVE_RUN_STATUSES))
        .values(
            status="interrupted",
            error="服务已重启；未自动重放命令",
            error_code="service_interrupted",
            finished_at=utcnow(),
        )
    )
    await session.flush()
    return int(result.rowcount or 0)


async def get_attachment_for_user(
    session: AsyncSession, attachment_id: str, user_id: str,
) -> Attachment:
    """按附件 ID、用户与会话归属查询附件，不匹配抛出 `AttachmentNotFoundError`。"""
    statement = select(Attachment).join(Conversation).where(
        Attachment.id == attachment_id,
        Attachment.user_id == user_id,
        Conversation.user_id == user_id,
    )
    attachment = (await session.exec(statement)).first()
    if attachment is None:
        raise AttachmentNotFoundError("附件不存在")
    return attachment


async def list_profile_source_messages(
    session: AsyncSession,
    user_id: str,
    *,
    after_id: int,
    limit: int = 120,
) -> list[MessageRow]:
    """读取用户某条消息之后的已完成对话消息，供画像增量抽取。"""
    statement = (
        select(Message)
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
    return [_message_row(row) for row in reversed(rows)]


async def find_attachment_by_hash(
    session: AsyncSession,
    *,
    user_id: str,
    conversation_id: str,
    sha256: str,
) -> Attachment | None:
    """按用户、会话和内容摘要查询已上传附件。"""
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
