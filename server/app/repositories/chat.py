"""Chat 唯一数据库访问层：会话、轮次、消息、运行状态与轮次附件。"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import and_, delete, update
from sqlalchemy.orm import load_only
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.database import utcnow
from app.models import (
    AgentRun,
    Attachment,
    Conversation,
    ConversationTurn,
    Message,
)
from app.storage.files import AttachmentMeta

ROLE_USER = "user"
ROLE_ASSISTANT = "assistant"
ROLE_TOOL = "tool"
ACTIVE_RUN_STATUSES = ("queued", "running")


class ConversationNotFoundError(Exception):
    """会话不存在或不属于当前用户。"""


class TurnNotFoundError(Exception):
    """轮次不存在或不属于当前用户与会话。"""


class TurnUnavailableError(Exception):
    """轮次已被提交、正在运行或当前动作不可用。"""


class RunConflictError(Exception):
    """同一轮次已经存在活动运行。"""


class AttachmentNotFoundError(Exception):
    """附件不存在或不属于当前会话。"""


class RegenerateUnavailableError(Exception):
    """会话缺少可重新生成或继续执行的目标轮次。"""


@dataclass(frozen=True)
class StoredMessage:
    """一条历史事实消息的只读快照，不携带 ORM 实体。"""

    id: int
    turn_id: int
    role: str
    content: str
    attachments: tuple[dict[str, Any], ...]
    tool_calls: tuple[dict[str, Any], ...]
    tool_call_id: str
    tool_name: str
    status: str


@dataclass(frozen=True)
class RunExecution:
    """单次运行领取后加载的完整输入、历史和附件视图。"""

    run_id: str
    user_id: str
    conversation_id: str
    turn_id: int
    action: str
    created_at: datetime
    messages: tuple[StoredMessage, ...]
    attachments: dict[str, AttachmentMeta]


def _stored_message(row: Message, attachments: tuple[dict[str, Any], ...] = ()) -> StoredMessage:
    """将消息实体复制为纯数据对象，并把轮次附件引用挂到用户消息上。"""
    assert row.id is not None
    return StoredMessage(
        id=int(row.id),
        turn_id=row.turn_id,
        role=row.role,
        content=row.content,
        attachments=attachments,
        tool_calls=tuple(row.tool_calls),
        tool_call_id=row.tool_call_id,
        tool_name=row.tool_name,
        status=row.status,
    )


def _attachment_meta(row: Attachment) -> AttachmentMeta:
    """将附件行复制为脱离会话的元数据快照，供 Chat 消息组装使用。"""
    return AttachmentMeta(
        attachment_id=row.id,
        filename=row.filename,
        kind=row.kind,
        mime=row.mime,
        stored=row.stored_path,
        extracted_path=row.extracted_path or None,
        text_length=row.text_length,
        extract_error=row.extract_error or None,
    )


def _refs_by_turn(attachments: Sequence[Attachment]) -> dict[int, tuple[dict[str, Any], ...]]:
    """按轮次收集已发送附件引用，保持 block_index 顺序。"""
    grouped: dict[int, list[dict[str, Any]]] = {}
    for row in attachments:
        if row.block_index is None:
            continue
        grouped.setdefault(row.turn_id, []).append({
            "block_index": int(row.block_index),
            "text_offset": int(row.text_offset),
            "attachment_id": row.id,
        })
    return {turn_id: tuple(items) for turn_id, items in grouped.items()}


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
    """为当前用户会话创建新的草稿轮次。"""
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


async def ensure_draft_turn(
    session: AsyncSession,
    *,
    user_id: str,
    conversation_id: str,
    turn_id: int,
) -> ConversationTurn:
    """校验并锁定尚未写入用户消息的草稿轮次。"""
    turn = await get_turn(
        session, user_id=user_id, conversation_id=conversation_id,
        turn_id=turn_id, for_update=True,
    )
    if await _has_user_message(
        session, user_id=user_id, conversation_id=conversation_id, turn_id=turn_id,
    ):
        raise TurnUnavailableError("该轮次已提交")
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
    """读取目标轮次最后一条助手消息。"""
    statement = (
        select(Message)
        .where(
            Message.user_id == user_id,
            Message.conversation_id == conversation_id,
            Message.turn_id == turn_id,
            Message.role == ROLE_ASSISTANT,
        )
        .order_by(col(Message.id).desc())
        .limit(1)
    )
    return (await session.exec(statement)).first()


async def _get_attachments_by_ids(
    session: AsyncSession,
    *,
    user_id: str,
    conversation_id: str,
    attachment_ids: Sequence[str],
) -> dict[str, Attachment]:
    """加载当前用户会话内的指定附件行。"""
    unique_ids = list(dict.fromkeys(aid for aid in attachment_ids if aid))
    if not unique_ids:
        return {}
    rows = list((await session.exec(
        select(Attachment).where(
            Attachment.user_id == user_id,
            Attachment.conversation_id == conversation_id,
            col(Attachment.id).in_(unique_ids),
        ).with_for_update()
    )).all())
    return {row.id: row for row in rows}


def _clone_attachment(
    source: Attachment,
    *,
    user_id: str,
    conversation_id: str,
    turn_id: int,
    block_index: int,
    text_offset: int,
) -> Attachment:
    """复制附件记录到目标轮次/位置，共享物理文件路径与摘要。"""
    return Attachment(
        user_id=user_id,
        conversation_id=conversation_id,
        turn_id=turn_id,
        filename=source.filename,
        ext=source.ext,
        kind=source.kind,
        mime=source.mime,
        size=source.size,
        sha256=source.sha256,
        stored_path=source.stored_path,
        extracted_path=source.extracted_path,
        text_length=source.text_length,
        extract_error=source.extract_error,
        block_index=block_index,
        text_offset=text_offset,
        created_at=utcnow(),
    )


async def create_run_turn(
    session: AsyncSession,
    *,
    user_id: str,
    conversation_id: str,
    action: str,
    turn_id: int | None = None,
    text: str = "",
    attachment_refs: Sequence[dict[str, Any]] = (),
) -> AgentRun:
    """建立一轮运行：发送时创建或复用草稿轮次，重试时绑定目标轮次。"""
    conversation = await get_conversation(session, conversation_id, user_id)
    now = utcnow()

    if action == "send":
        if turn_id is None:
            turn = await create_turn(session, user_id=user_id, conversation_id=conversation_id)
        else:
            turn = await get_turn(
                session, user_id=user_id, conversation_id=conversation_id,
                turn_id=turn_id, for_update=True,
            )
            if await _has_user_message(
                session, user_id=user_id, conversation_id=conversation_id, turn_id=turn_id,
            ) or await _has_active_run_for_turn(
                session, user_id=user_id, conversation_id=conversation_id, turn_id=turn_id,
            ):
                raise TurnUnavailableError("该轮次已提交或正在运行")
        assert turn.id is not None

        refs = [
            {
                "block_index": int(ref.get("block_index") or 0),
                "text_offset": int(ref.get("text_offset") or 0),
                "attachment_id": str(ref.get("attachment_id") or ""),
            }
            for ref in attachment_refs
        ]
        attachments = await _get_attachments_by_ids(
            session,
            user_id=user_id,
            conversation_id=conversation_id,
            attachment_ids=[ref["attachment_id"] for ref in refs],
        )
        if len(attachments) != len({ref["attachment_id"] for ref in refs if ref["attachment_id"]}):
            raise AttachmentNotFoundError("附件不存在或不属于当前会话")

        had_user_message = (await session.exec(
            select(Message.id).where(
                Message.user_id == user_id,
                Message.conversation_id == conversation_id,
                Message.role == ROLE_USER,
            ).limit(1)
        )).first() is not None

        run = AgentRun(
            user_id=user_id,
            conversation_id=conversation_id,
            turn_id=turn.id,
            action=action,
            created_at=now,
        )
        session.add(run)
        await session.flush()

        message = Message(
            user_id=user_id,
            conversation_id=conversation_id,
            turn_id=turn.id,
            run_id=run.id,
            role=ROLE_USER,
            content=text,
            tool_calls=[],
            status="completed",
            created_at=now,
        )
        session.add(message)
        await session.flush()

        first_attachment_name = ""
        used_source_ids: set[str] = set()
        for ref in refs:
            source = attachments[ref["attachment_id"]]
            if not first_attachment_name:
                first_attachment_name = source.filename
            can_reuse = (
                source.block_index is None
                and source.id not in used_source_ids
            )
            if can_reuse:
                source.turn_id = turn.id
                source.block_index = ref["block_index"]
                source.text_offset = ref["text_offset"]
                session.add(source)
                used_source_ids.add(source.id)
            else:
                session.add(_clone_attachment(
                    source,
                    user_id=user_id,
                    conversation_id=conversation_id,
                    turn_id=turn.id,
                    block_index=ref["block_index"],
                    text_offset=ref["text_offset"],
                ))

        excerpt = re.sub(r"\s+", " ", text).strip()[:160]
        if not had_user_message and not conversation.title.strip():
            title_seed = excerpt or first_attachment_name
            if title_seed:
                conversation.title = title_seed[:20]
        await session.flush()
    else:
        if turn_id is None:
            raise RegenerateUnavailableError("缺少目标轮次")
        turn = await get_turn(
            session, user_id=user_id, conversation_id=conversation_id,
            turn_id=turn_id, for_update=True,
        )
        assert turn.id is not None
        user_message = (await session.exec(
            select(Message).where(
                Message.user_id == user_id,
                Message.conversation_id == conversation_id,
                Message.turn_id == turn.id,
                Message.role == ROLE_USER,
            ).limit(1)
        )).first()
        if user_message is None:
            raise RegenerateUnavailableError("该轮次缺少可继续执行的提问记录")
        if await _has_active_run_for_turn(
            session, user_id=user_id, conversation_id=conversation_id, turn_id=turn.id,
        ):
            raise RunConflictError("该轮次正在运行")
        if action == "resume":
            last_answer = await _latest_assistant_in_turn(
                session, user_id=user_id, conversation_id=conversation_id, turn_id=turn.id,
            )
            if last_answer is not None and last_answer.status == "completed":
                raise RegenerateUnavailableError("该轮对话已完成，请使用重新生成")
        elif action == "regenerate":
            await session.exec(
                delete(Message).where(
                    Message.user_id == user_id,
                    Message.conversation_id == conversation_id,
                    Message.turn_id == turn.id,
                    Message.role != ROLE_USER,
                )
            )
            await session.flush()
        run = AgentRun(
            user_id=user_id,
            conversation_id=conversation_id,
            turn_id=turn.id,
            action=action,
            created_at=now,
        )
        session.add(run)
        await session.flush()

    conversation.updated_at = now
    session.add(conversation)
    await session.flush()
    return run


async def claim_run(session: AsyncSession, run_id: str) -> RunExecution | None:
    """领取待执行运行并读取截至本轮的用户、会话、消息与附件快照。"""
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

    rows = list((await session.exec(
        select(Message)
        .where(
            Message.user_id == run.user_id,
            Message.conversation_id == run.conversation_id,
            col(Message.turn_id) <= run.turn_id,
        )
        .order_by(col(Message.turn_id), col(Message.created_at), col(Message.id))
    )).all())
    attachment_rows = list((await session.exec(
        select(Attachment)
        .where(
            Attachment.user_id == run.user_id,
            Attachment.conversation_id == run.conversation_id,
            col(Attachment.turn_id) <= run.turn_id,
            col(Attachment.block_index).is_not(None),
        )
        .order_by(col(Attachment.turn_id), col(Attachment.block_index))
    )).all())
    refs_by_turn = _refs_by_turn(attachment_rows)
    stored = tuple(
        _stored_message(
            row,
            refs_by_turn.get(row.turn_id, ()) if row.role == ROLE_USER else (),
        )
        for row in rows
    )
    return RunExecution(
        run_id=run.id,
        user_id=run.user_id,
        conversation_id=run.conversation_id,
        turn_id=run.turn_id,
        action=run.action,
        created_at=run.created_at,
        messages=stored,
        attachments={row.id: _attachment_meta(row) for row in attachment_rows},
    )


async def append_message(
    session: AsyncSession,
    *,
    user_id: str,
    conversation_id: str,
    turn_id: int,
    run_id: str,
    role: str,
    content: str,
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
        content=content,
        thinking=thinking,
        tool_calls=list(tool_calls),
        tool_call_id=tool_call_id,
        tool_name=tool_name,
        status=status,
        created_at=utcnow(),
    )
    session.add(row)
    await session.flush()
    assert row.id is not None
    return int(row.id)


async def finalize_run(
    session: AsyncSession,
    run_id: str,
    *,
    status: str,
    error: str,
    error_code: str = "",
    fallback_text: str | None = None,
) -> tuple[AgentRun | None, bool]:
    """写入唯一终态，返回运行与本次是否真正完成状态转移。"""
    run = (await session.exec(
        select(AgentRun).where(AgentRun.id == run_id)
    )).first()
    if run is None:
        return None, False
    if run.status not in ACTIVE_RUN_STATUSES:
        return run, False
    if fallback_text is not None:
        session.add(Message(
            user_id=run.user_id,
            conversation_id=run.conversation_id,
            turn_id=run.turn_id,
            run_id=run.id,
            role=ROLE_ASSISTANT,
            content=fallback_text,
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


async def list_messages(
    session: AsyncSession,
    *,
    user_id: str,
    conversation_id: str,
    limit: int = 0,
) -> list[Message]:
    """按轮次、时间和行顺序读取当前用户会话的事实消息。"""
    statement = (
        select(Message)
        .where(
            Message.user_id == user_id,
            Message.conversation_id == conversation_id,
        )
        .order_by(col(Message.turn_id), col(Message.created_at), col(Message.id))
    )
    if limit > 0:
        statement = statement.limit(limit)
    return list((await session.exec(statement)).all())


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
) -> list[StoredMessage]:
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
    return [_stored_message(row) for row in reversed(rows)]


async def find_attachment_by_hash(
    session: AsyncSession,
    *,
    user_id: str,
    conversation_id: str,
    sha256: str,
) -> Attachment | None:
    """按用户、会话和内容摘要查询可复用附件。"""
    statement = (
        select(Attachment)
        .where(
            Attachment.user_id == user_id,
            Attachment.conversation_id == conversation_id,
            Attachment.sha256 == sha256,
        )
        .order_by(col(Attachment.created_at).desc())
        .limit(1)
    )
    return (await session.exec(statement)).first()


async def find_pending_attachment(
    session: AsyncSession,
    *,
    user_id: str,
    conversation_id: str,
    turn_id: int,
    sha256: str,
) -> Attachment | None:
    """查询草稿轮次中尚未分配位置的同内容附件。"""
    statement = (
        select(Attachment)
        .where(
            Attachment.user_id == user_id,
            Attachment.conversation_id == conversation_id,
            Attachment.turn_id == turn_id,
            Attachment.sha256 == sha256,
            col(Attachment.block_index).is_(None),
        )
        .limit(1)
    )
    return (await session.exec(statement)).first()


async def find_pending_by_hash(
    session: AsyncSession,
    *,
    user_id: str,
    conversation_id: str,
    sha256: str,
) -> Attachment | None:
    """查询当前会话任意草稿轮次中尚未发送的同内容附件。"""
    statement = (
        select(Attachment)
        .where(
            Attachment.user_id == user_id,
            Attachment.conversation_id == conversation_id,
            Attachment.sha256 == sha256,
            col(Attachment.block_index).is_(None),
        )
        .order_by(col(Attachment.created_at).desc())
        .limit(1)
    )
    return (await session.exec(statement)).first()


async def list_sent_attachments(
    session: AsyncSession,
    *,
    user_id: str,
    conversation_id: str,
    max_turn_id: int | None = None,
    turn_ids: Sequence[int] | None = None,
) -> list[Attachment]:
    """按轮次与内容块顺序读取已发送附件。"""
    statement = select(Attachment).where(
        Attachment.user_id == user_id,
        Attachment.conversation_id == conversation_id,
        col(Attachment.block_index).is_not(None),
    )
    if max_turn_id is not None:
        statement = statement.where(col(Attachment.turn_id) <= max_turn_id)
    if turn_ids is not None:
        unique = list(dict.fromkeys(turn_ids))
        if not unique:
            return []
        statement = statement.where(col(Attachment.turn_id).in_(unique))
    statement = statement.order_by(col(Attachment.turn_id), col(Attachment.block_index))
    return list((await session.exec(statement)).all())


async def list_turn_user_message_ids(
    session: AsyncSession,
    *,
    user_id: str,
    conversation_id: str,
    max_turn_id: int | None = None,
) -> list[int]:
    """读取有用户消息的轮次 id，用于附件发送顺序中的轮次编号。"""
    statement = select(Message.turn_id).where(
        Message.user_id == user_id,
        Message.conversation_id == conversation_id,
        Message.role == ROLE_USER,
    ).order_by(col(Message.turn_id))
    if max_turn_id is not None:
        statement = statement.where(col(Message.turn_id) <= max_turn_id)
    return [int(value) for value in (await session.exec(statement)).all()]


async def latest_sent_turn_id(
    session: AsyncSession, *, user_id: str, conversation_id: str,
) -> int | None:
    """读取当前用户会话最后一条已完成发送的轮次 id。"""
    value = (await session.exec(
        select(Message.turn_id)
        .where(
            Message.user_id == user_id,
            Message.conversation_id == conversation_id,
            Message.role == ROLE_USER,
        )
        .order_by(col(Message.turn_id).desc())
        .limit(1)
    )).first()
    return int(value) if value is not None else None


async def load_turn_execution(
    session: AsyncSession,
    *,
    user_id: str,
    conversation_id: str,
    turn_id: int,
    run_id: str = "",
    action: str = "estimate",
) -> RunExecution:
    """按指定轮次边界加载消息、附件与用户上下文快照。"""
    turn = await get_turn(
        session, user_id=user_id, conversation_id=conversation_id, turn_id=turn_id,
    )
    rows = list((await session.exec(
        select(Message)
        .where(
            Message.user_id == user_id,
            Message.conversation_id == conversation_id,
            col(Message.turn_id) <= turn_id,
        )
        .order_by(col(Message.turn_id), col(Message.created_at), col(Message.id))
    )).all())
    attachment_rows = await list_sent_attachments(
        session, user_id=user_id, conversation_id=conversation_id, max_turn_id=turn_id,
    )
    refs_by_turn = _refs_by_turn(attachment_rows)
    stored = tuple(
        _stored_message(
            row,
            refs_by_turn.get(row.turn_id, ()) if row.role == ROLE_USER else (),
        )
        for row in rows
    )
    return RunExecution(
        run_id=run_id,
        user_id=user_id,
        conversation_id=conversation_id,
        turn_id=turn.id or turn_id,
        action=action,
        created_at=turn.created_at,
        messages=stored,
        attachments={row.id: _attachment_meta(row) for row in attachment_rows},
    )
