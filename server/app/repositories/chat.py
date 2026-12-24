"""Chat 唯一数据库访问层：会话、消息、运行状态迁移与附件检索。"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import and_, case, delete, func, update
from sqlalchemy.orm import load_only
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.database import utcnow
from app.models import (
    AgentRun,
    Attachment,
    Conversation,
    Message,
    MessageAttachment,
)
from app.storage.files import AttachmentMeta

ROLE_USER = "user"
ROLE_ASSISTANT = "assistant"
ROLE_TOOL = "tool"


class ConversationNotFoundError(Exception):
    """会话不存在或不属于当前用户。"""


class AttachmentNotFoundError(Exception):
    """附件不存在或不属于当前会话。"""


class ConversationBusyError(Exception):
    """同一会话已有活动运行。"""


class RegenerateUnavailableError(Exception):
    """会话缺少可重新生成或继续执行的最后一轮用户记录。"""


@dataclass(frozen=True)
class StoredMessage:
    """一条历史事实消息的只读快照，不携带 ORM 实体。"""

    id: int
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
    action: str
    created_at: datetime
    messages: tuple[StoredMessage, ...]
    attachments: dict[str, AttachmentMeta]
    latest_user_message_id: int | None


def _stored_message(row: Message) -> StoredMessage:
    """将消息实体复制为纯数据对象，边界外不再触碰 ORM 属性。"""
    assert row.id is not None
    return StoredMessage(
        id=int(row.id),
        role=row.role,
        content=row.content,
        attachments=tuple(row.attachments),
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
        stored=row.stored,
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
    *,
    lock: bool = False,
) -> Conversation:
    """按归属查询会话；需要建立运行或删除时加行锁串行化同会话写入。"""
    statement = select(Conversation).where(
        Conversation.id == conversation_id,
        Conversation.user_id == user_id,
    )
    if lock:
        statement = statement.with_for_update().execution_options(populate_existing=True)
    conversation = (await session.exec(statement)).first()
    if conversation is None:
        raise ConversationNotFoundError("会话不存在")
    return conversation


async def delete_conversation(
    session: AsyncSession, conversation_id: str, user_id: str,
) -> None:
    """在会话行锁内确认无活动运行后，物理删除会话及其全部关联记录。"""
    conversation = await get_conversation(session, conversation_id, user_id, lock=True)
    if await has_active_run(session, conversation_id):
        raise ConversationBusyError("会话正在运行，请等待本轮结束")
    # 显式按外键依赖顺序删除子表，避免依赖数据库级联行为；删除与建运行共用会话行锁。
    await session.exec(
        delete(MessageAttachment).where(MessageAttachment.conversation_id == conversation_id)
    )
    await session.exec(delete(Message).where(Message.conversation_id == conversation_id))
    await session.exec(delete(Attachment).where(Attachment.conversation_id == conversation_id))
    await session.exec(delete(AgentRun).where(AgentRun.conversation_id == conversation_id))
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
    """按最近活跃时间读取会话，并关联每个会话当前唯一的活跃运行摘要。"""
    statement = (
        select(Conversation, AgentRun)
        .outerjoin(AgentRun, and_(
            AgentRun.active_key == Conversation.id,
            AgentRun.user_id == Conversation.user_id,
            AgentRun.conversation_id == Conversation.id,
        ))
        .options(load_only(AgentRun.id, AgentRun.status, AgentRun.action, AgentRun.created_at))
        .where(Conversation.user_id == user_id)
        .order_by(col(Conversation.updated_at).desc())
        .limit(limit)
    )
    return (await session.exec(statement)).all()


async def has_active_run(
    session: AsyncSession,
    conversation_id: str,
    *,
    lock: bool = False,
) -> bool:
    """仅查询活动运行主键；建运行时用当前锁定读，避免旧 MVCC 快照漏判。"""
    statement = select(AgentRun.id).where(AgentRun.active_key == conversation_id)
    if lock:
        # REPEATABLE READ 下普通 SELECT 可能读事务早先的快照；锁定读会等待并看到
        # 前一提交释放的 active_key，供同会话提交的 409 业务判断使用。
        statement = statement.with_for_update()
    return (await session.exec(statement)).first() is not None


async def list_active_runs(session: AsyncSession, user_id: str) -> list[AgentRun]:
    """读取用户订阅状态流时所需的活跃运行快照。"""
    statement = select(AgentRun).where(
        AgentRun.user_id == user_id,
        col(AgentRun.active_key).is_not(None),
    ).options(load_only(
        AgentRun.id, AgentRun.conversation_id, AgentRun.status,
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


async def is_run_active(session: AsyncSession, run_id: str) -> bool:
    """仅查询活动锁，供事件订阅在无新帧时判断运行是否仍可产生事件。"""
    statement = select(AgentRun.active_key).where(AgentRun.id == run_id)
    return (await session.exec(statement)).one_or_none() is not None


async def _write_attachment_projections(
    session: AsyncSession,
    conversation_id: str,
    message: Message,
    excerpt: str,
    attachments_by_id: dict[str, Attachment],
) -> None:
    """为用户消息中的附件写入不可变发送位置索引，与消息处于同一事务。"""
    if not message.attachments or message.id is None:
        return
    msg_count = (await session.exec(
        select(func.count(col(Message.id))).where(
            Message.conversation_id == conversation_id,
            Message.role == ROLE_USER,
            col(Message.id) <= message.id,
        )
    )).one()
    seq_row = (await session.exec(
        select(
            func.coalesce(func.max(MessageAttachment.send_seq), 0),
            func.coalesce(
                func.max(case((MessageAttachment.attachment_kind == "image", MessageAttachment.kind_seq), else_=0)),
                0,
            ),
            func.coalesce(
                func.max(case((MessageAttachment.attachment_kind != "image", MessageAttachment.kind_seq), else_=0)),
                0,
            ),
        ).where(MessageAttachment.conversation_id == conversation_id)
    )).one()
    send_seq, image_seq, doc_seq = int(seq_row[0]), int(seq_row[1]), int(seq_row[2])
    for ref in message.attachments:
        att = attachments_by_id.get(str(ref.get("attachment_id") or ""))
        if att is None:
            continue
        send_seq += 1
        if att.kind == "image":
            image_seq += 1
            kind_seq = image_seq
        else:
            doc_seq += 1
            kind_seq = doc_seq
        session.add(MessageAttachment(
            conversation_id=conversation_id,
            message_id=int(message.id),
            message_index=int(msg_count),
            block_index=int(ref.get("block_index") or 0),
            send_seq=send_seq,
            kind_seq=kind_seq,
            attachment_id=att.id,
            attachment_kind=att.kind,
            message_excerpt=excerpt,
            created_at=utcnow(),
        ))


async def _delete_messages_after(session: AsyncSession, conversation_id: str, after_id: int) -> None:
    """删除指定用户消息之后的全部助手与工具行及附件投影。"""
    trailing_ids = select(Message.id).where(
        Message.conversation_id == conversation_id,
        col(Message.id) > after_id,
    )
    await session.exec(
        delete(MessageAttachment).where(col(MessageAttachment.message_id).in_(trailing_ids))
    )
    await session.exec(
        delete(Message).where(Message.conversation_id == conversation_id, col(Message.id) > after_id)
    )
    await session.flush()


async def _latest_user_message(session: AsyncSession, conversation_id: str) -> Message | None:
    """读取会话最后一条用户消息，作为重新生成或继续执行的事实锚点。"""
    statement = (
        select(Message)
        .where(Message.conversation_id == conversation_id, Message.role == ROLE_USER)
        .order_by(col(Message.id).desc())
        .limit(1)
    )
    return (await session.exec(statement)).first()


async def create_run_turn(
    session: AsyncSession,
    *,
    user_id: str,
    conversation_id: str,
    action: str,
    text: str = "",
    attachment_refs: Sequence[dict[str, Any]] = (),
) -> AgentRun:
    """在会话行锁内建立一轮运行，并按动作写入或复用用户消息。

    调用方必须处于事务中；唯一 active_key 约束仍是并发占用的最终保证。
    """
    conversation = await get_conversation(session, conversation_id, user_id, lock=True)
    if await has_active_run(session, conversation_id, lock=True):
        raise ConversationBusyError("会话正在运行，请等待本轮结束")

    now = utcnow()
    attachments_by_id: dict[str, Attachment] = {}
    if action == "send":
        attachment_ids = list(dict.fromkeys(
            str(ref.get("attachment_id") or "") for ref in attachment_refs
        ))
        if attachment_ids:
            rows = list((await session.exec(
                select(Attachment).where(
                    Attachment.conversation_id == conversation_id,
                    col(Attachment.id).in_(attachment_ids),
                )
            )).all())
            attachments_by_id = {row.id: row for row in rows}
            if len(attachments_by_id) != len(attachment_ids):
                raise AttachmentNotFoundError("附件不存在或不属于当前会话")
    else:
        user_message = await _latest_user_message(session, conversation_id)
        if user_message is None:
            raise RegenerateUnavailableError("该会话缺少可继续执行的提问记录")
        if action == "resume":
            last_answer = (await session.exec(
                select(Message)
                .where(
                    Message.conversation_id == conversation_id,
                    Message.role == ROLE_ASSISTANT,
                    col(Message.id) > int(user_message.id or 0),
                )
                .order_by(col(Message.id).desc())
                .limit(1)
            )).first()
            if last_answer is not None and last_answer.status == "completed":
                raise RegenerateUnavailableError("该轮对话已完成，请使用重新生成")
        if action == "regenerate":
            await _delete_messages_after(session, conversation_id, int(user_message.id or 0))

    run = AgentRun(
        user_id=user_id,
        conversation_id=conversation_id,
        active_key=conversation_id,
        action=action,
        created_at=now,
    )
    session.add(run)
    if action == "send":
        excerpt = re.sub(r"\s+", " ", text).strip()[:160]
        refs = [
            {
                "block_index": int(ref.get("block_index") or 0),
                "text_offset": int(ref.get("text_offset") or 0),
                "attachment_id": str(ref.get("attachment_id") or ""),
            }
            for ref in attachment_refs
        ]
        message = Message(
            conversation_id=conversation_id,
            run_id=run.id,
            role=ROLE_USER,
            content=text,
            attachments=refs,
            status="completed",
            created_at=now,
        )
        first_turn = (
            not conversation.title.strip()
            and await _latest_user_message(session, conversation_id) is None
        )
        session.add(message)
        if first_turn:
            first_attachment = next(iter(attachments_by_id.values()), None)
            title_seed = excerpt or (
                first_attachment.filename if first_attachment is not None else ""
            )
            if title_seed:
                conversation.title = title_seed[:20]
        await session.flush()
        await _write_attachment_projections(
            session, conversation_id, message, excerpt, attachments_by_id,
        )
    conversation.updated_at = now
    session.add(conversation)
    await session.flush()
    return run


async def claim_run(session: AsyncSession, run_id: str) -> RunExecution | None:
    """领取仍持有活动锁的运行并读取本轮完整消息与附件快照。"""
    run = (await session.exec(
        select(AgentRun).where(AgentRun.id == run_id).with_for_update()
    )).first()
    if run is None or run.active_key is None:
        return None
    run.status = "running"
    session.add(run)
    await session.flush()

    rows = list((await session.exec(
        select(Message)
        .where(Message.conversation_id == run.conversation_id)
        .order_by(col(Message.id))
    )).all())
    sent_ids = {
        ref["attachment_id"]
        for row in rows if row.role == ROLE_USER
        for ref in row.attachments if ref.get("attachment_id")
    }
    attachments = await find_attachments(session, run.conversation_id, list(sent_ids))
    latest_user_id = next(
        (int(row.id) for row in reversed(rows) if row.role == ROLE_USER and row.id is not None),
        None,
    )
    return RunExecution(
        run_id=run.id,
        user_id=run.user_id,
        conversation_id=run.conversation_id,
        action=run.action,
        created_at=run.created_at,
        messages=tuple(_stored_message(row) for row in rows),
        attachments={item.id: _attachment_meta(item) for item in attachments},
        latest_user_message_id=latest_user_id,
    )


async def append_message(
    session: AsyncSession,
    *,
    conversation_id: str,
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
        conversation_id=conversation_id,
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
    """原子释放活动锁并写入唯一终态，返回运行与本次是否真正完成转移。

    已有终态时返回 ``(run, False)``，调用方不得再次广播或补帧。fallback_text
    仅在运行仍活动且尚无最终回答时写入，半成品与终态处于同一事务。
    """
    run = (await session.exec(
        select(AgentRun).where(AgentRun.id == run_id).with_for_update()
    )).first()
    if run is None:
        return None, False
    if run.active_key is None:
        return run, False
    if fallback_text is not None:
        session.add(Message(
            conversation_id=run.conversation_id,
            run_id=run.id,
            role=ROLE_ASSISTANT,
            content=fallback_text,
            status=status,
            created_at=utcnow(),
        ))
    run.status = status
    run.error = error
    run.error_code = error_code
    run.active_key = None
    run.finished_at = utcnow()
    session.add(run)
    await session.flush()
    return run, True


async def mark_orphaned_runs_interrupted(session: AsyncSession) -> int:
    """服务启动时释放上次进程遗留的活动锁，不重放任何命令。"""
    result = await session.exec(
        update(AgentRun)
        .where(col(AgentRun.active_key).is_not(None))
        .values(
            status="interrupted",
            error="服务已重启；未自动重放命令",
            error_code="service_interrupted",
            active_key=None,
            finished_at=utcnow(),
        )
    )
    await session.flush()
    return int(result.rowcount or 0)


async def list_messages(
    session: AsyncSession, conversation_id: str, *, limit: int = 0,
) -> list[Message]:
    """按主键读取完整事实历史；非正数 limit 表示不截断。"""
    statement = select(Message).where(Message.conversation_id == conversation_id).order_by(col(Message.id))
    if limit > 0:
        statement = statement.limit(limit)
    return list((await session.exec(statement)).all())


async def get_attachment_for_user(session: AsyncSession, attachment_id: str, user_id: str) -> Attachment:
    """按附件 ID 与用户归属查询附件，不匹配抛出 `AttachmentNotFoundError`。"""
    statement = select(Attachment).join(Conversation).where(
        Attachment.id == attachment_id, Conversation.user_id == user_id,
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
        .join(Conversation, Conversation.id == Message.conversation_id)
        .where(
            Conversation.user_id == user_id,
            col(Message.id) > after_id,
            col(Message.role).in_([ROLE_USER, ROLE_ASSISTANT]),
            Message.status == "completed",
        )
        .order_by(col(Message.id).desc())
        .limit(limit)
    )
    rows = list((await session.exec(statement)).all())
    return [_stored_message(row) for row in reversed(rows)]


async def find_attachments(
    session: AsyncSession,
    conversation_id: str,
    attachment_ids: list[str],
) -> list[Attachment]:
    """在已授权会话内查询附件，并恢复调用方请求的去重顺序。"""
    unique_ids = list(dict.fromkeys(attachment_ids))
    if not unique_ids:
        return []
    statement = select(Attachment).where(
        col(Attachment.id).in_(unique_ids),
        Attachment.conversation_id == conversation_id,
    )
    rows = list((await session.exec(statement)).all())
    by_id = {row.id: row for row in rows}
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


async def list_attachment_mentions(
    session: AsyncSession,
    *,
    conversation_id: str,
    max_user_message_id: int,
) -> list[tuple[MessageAttachment, Attachment]]:
    """按发送顺序全量列出截至当前提问的已发送附件与附件元数据。

    模型侧列表工具不接收分页或过滤参数，因此这里不能截断结果；
    较早或重复发送的附件记录必须全部返回，模型才能定位历史材料。
    """
    statement = (
        select(MessageAttachment, Attachment)
        .join(Attachment, Attachment.id == MessageAttachment.attachment_id)
        .where(
            MessageAttachment.conversation_id == conversation_id,
            col(MessageAttachment.message_id) <= max_user_message_id,
        )
        .order_by(col(MessageAttachment.send_seq).asc())
    )
    return list((await session.exec(statement)).all())
