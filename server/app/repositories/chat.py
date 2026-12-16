"""Chat 数据库查询和写入；事务提交由 Service 决定。"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from sqlalchemy import and_, case, delete, func, or_
from sqlalchemy.orm import defer, load_only
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.database import utcnow
from app.models import (
    AgentRun,
    Attachment,
    AttachmentAnalysis,
    AttachmentAnalysisItem,
    Conversation,
    Message,
    MessageAttachment,
)

ROLE_USER = "user"
ROLE_ASSISTANT = "assistant"


def is_attachment_block(block: Any) -> bool:
    """判断单个消息内容块是否为合法的附件引用块（image 或 file 且含字符串 attachment_id）。"""
    return (
        isinstance(block, dict)
        and block.get("type") in {"image", "file"}
        and isinstance(block.get("attachment_id"), str)
    )


def extract_attachment_ids(content: Sequence[dict[str, Any]]) -> list[str]:
    """按首次出现顺序提取消息内容块中的附件 ID。"""
    return list(dict.fromkeys(
        block["attachment_id"]
        for block in content
        if is_attachment_block(block)
    ))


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


async def assert_conversation_access(
    session: AsyncSession,
    conversation_id: str,
    user_id: str,
) -> None:
    """仅查询主键列校验未软删除会话的用户归属，不读取 context_messages 与 input_context 快照。"""
    statement = (
        select(Conversation.id)
        .where(
            Conversation.id == conversation_id,
            Conversation.user_id == user_id,
            col(Conversation.deleted_at).is_(None),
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
    include_snapshots: bool = True,
) -> Conversation:
    """按 ID 与归属用户查询未软删除的会话；不存在或无权访问时抛出 `ConversationNotFoundError`。"""
    statement = select(Conversation).where(
        Conversation.id == conversation_id,
        Conversation.user_id == user_id,
        col(Conversation.deleted_at).is_(None),
    )
    if not include_snapshots:
        statement = statement.options(
            defer(Conversation.context_messages),
            defer(Conversation.input_context),
        )
    if lock:
        statement = statement.with_for_update().execution_options(populate_existing=True)
    conversation = (await session.exec(statement)).first()
    if conversation is None:
        raise ConversationNotFoundError("会话不存在")
    return conversation


async def list_conversations(
    session: AsyncSession, user_id: str, limit: int = 50
) -> Sequence[tuple[Conversation, AgentRun | None]]:
    """按最近活跃时间读取一页会话，并关联每个会话当前唯一的活跃运行摘要。"""
    statement = (
        select(Conversation, AgentRun)
        .outerjoin(AgentRun, and_(
            AgentRun.active_key == Conversation.id,
            AgentRun.user_id == Conversation.user_id,
            AgentRun.conversation_id == Conversation.id,
        ))
        .options(
            defer(Conversation.context_messages),
            defer(Conversation.input_context),
            load_only(AgentRun.id, AgentRun.status, AgentRun.action, AgentRun.created_at),
        )
        .where(Conversation.user_id == user_id, col(Conversation.deleted_at).is_(None))
        .order_by(col(Conversation.updated_at).desc())
        .limit(limit)
    )
    return (await session.exec(statement)).all()


async def has_active_run(session: AsyncSession, conversation_id: str) -> bool:
    """仅查询运行主键，检查会话是否被占用。"""
    statement = select(AgentRun.id).where(AgentRun.active_key == conversation_id)
    return (await session.exec(statement)).first() is not None


async def list_active_runs(session: AsyncSession, user_id: str) -> list[AgentRun]:
    """读取用户订阅状态流时所需的活跃运行快照。"""
    statement = select(AgentRun).where(
        AgentRun.user_id == user_id,
        col(AgentRun.active_key).is_not(None),
    ).options(load_only(
        AgentRun.id, AgentRun.conversation_id, AgentRun.status,
        AgentRun.action, AgentRun.created_at, AgentRun.error,
    ))
    return list((await session.exec(statement)).all())


async def get_owned_run(session: AsyncSession, user_id: str, run_id: str) -> AgentRun:
    """查询用户在有效会话中的运行状态，跳过仅供历史回放使用的时间线。"""
    statement = (
        select(AgentRun)
        .join(Conversation, Conversation.id == AgentRun.conversation_id)
        .where(
            AgentRun.id == run_id,
            AgentRun.user_id == user_id,
            Conversation.user_id == user_id,
            col(Conversation.deleted_at).is_(None),
        )
        .options(defer(AgentRun.timeline))
    )
    run = (await session.exec(statement)).first()
    if run is None:
        raise ConversationNotFoundError("运行不存在")
    return run


async def find_active_conversation_ids(
    session: AsyncSession,
    conversation_ids: Sequence[str],
) -> set[str]:
    """批量查询给定会话集合中仍存在活跃运行的会话 ID。"""
    unique_ids = list(dict.fromkeys(cid for cid in conversation_ids if cid))
    if not unique_ids:
        return set()
    statement = select(AgentRun.active_key).where(col(AgentRun.active_key).in_(unique_ids))
    return {str(cid) for cid in (await session.exec(statement)).all() if cid is not None}


async def list_runs_by_answer_ids(
    session: AsyncSession,
    answer_ids: Sequence[int],
) -> dict[int, AgentRun]:
    """按助手消息主键批量查询对应的 AgentRun 映射，供历史消息装配使用。"""
    unique_ids = list(dict.fromkeys(answer_ids))
    if not unique_ids:
        return {}
    statement = select(AgentRun).where(col(AgentRun.assistant_message_id).in_(unique_ids))
    return {
        run.assistant_message_id: run
        for run in (await session.exec(statement)).all()
        if run.assistant_message_id is not None
    }


async def get_last_assistant_after(
    session: AsyncSession,
    conversation_id: str,
    after_user_message_id: int,
) -> Message | None:
    """查询指定用户消息之后的最后一条助手消息，用于判断续跑前置条件。"""
    statement = (
        select(Message)
        .where(
            Message.conversation_id == conversation_id,
            Message.role == ROLE_ASSISTANT,
            col(Message.id) > after_user_message_id,
        )
        .order_by(col(Message.id).desc())
        .limit(1)
    )
    return (await session.exec(statement)).first()


async def save_user_turn(
    session: AsyncSession,
    conversation: Conversation,
    *,
    content: list[dict[str, Any]],
    auto_title: str | None = None,
    attachments_by_id: dict[str, Attachment] | None = None,
) -> Message:
    """保存用户内容块、附件发送位置投影与重生成输入快照，均在同一事务内写入。"""
    now = utcnow()
    message = Message(
        conversation_id=conversation.id, role=ROLE_USER, content=content,
        created_at=now,
    )
    conversation.input_context = conversation.context_messages
    conversation.checkpoint_user_message_id = None
    conversation.updated_at = now
    if auto_title:
        conversation.title = auto_title[:200]
    session.add(message)
    session.add(conversation)
    await session.flush()

    attachment_blocks = [
        (block_index, block["attachment_id"])
        for block_index, block in enumerate(content, start=1)
        if is_attachment_block(block)
    ]
    if attachment_blocks and message.id is not None:
        # 仅在含附件的消息上写入不可变位置投影，纯文本聊天零额外查询。
        lookup = attachments_by_id
        if lookup is None:
            loaded = await find_attachments(
                session, conversation.id, [aid for _, aid in attachment_blocks],
            )
            lookup = {item.id: item for item in loaded}
        msg_count = (await session.exec(
            select(func.count(col(Message.id))).where(
                Message.conversation_id == conversation.id,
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
            ).where(MessageAttachment.conversation_id == conversation.id)
        )).one()
        send_seq, image_seq, doc_seq = int(seq_row[0]), int(seq_row[1]), int(seq_row[2])
        raw_text = "".join(
            str(block.get("text") or "")
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        )
        excerpt = re.sub(r"\s+", " ", raw_text).strip()[:160]
        for block_index, aid in attachment_blocks:
            att = lookup.get(aid)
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
                conversation_id=conversation.id,
                message_id=message.id,
                message_index=int(msg_count),
                block_index=block_index,
                send_seq=send_seq,
                kind_seq=kind_seq,
                attachment_id=att.id,
                attachment_kind=att.kind,
                message_excerpt=excerpt,
                created_at=now,
            ))
        await session.flush()
    return message


async def list_messages(
    session: AsyncSession, conversation_id: str, *, limit: int = 0,
) -> list[Message]:
    """按数据库主键读取可见展示历史，不参与模型上下文恢复。"""
    statement = select(Message).where(Message.conversation_id == conversation_id).order_by(col(Message.id))
    if limit > 0:
        statement = statement.limit(limit)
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


async def resolve_sent_attachment_id(
    session: AsyncSession,
    conversation_id: str,
    max_user_message_id: int,
    ref_or_id: str,
) -> str | None:
    """按索引点查截至当前提问已实际发送的附件 ID（支持附件 ID、原件路径或提取全文路径）。"""
    key = ref_or_id.strip().lstrip("/")
    if not key:
        return None
    statement = (
        select(Attachment.id)
        .join(MessageAttachment, MessageAttachment.attachment_id == Attachment.id)
        .where(
            Attachment.conversation_id == conversation_id,
            MessageAttachment.conversation_id == conversation_id,
            col(MessageAttachment.message_id) <= max_user_message_id,
            or_(
                Attachment.id == key,
                Attachment.stored == key,
                Attachment.extracted_path == key,
            ),
        )
        .limit(1)
    )
    return (await session.exec(statement)).first()


async def filter_sent_attachment_ids(
    session: AsyncSession,
    conversation_id: str,
    max_user_message_id: int,
    candidate_ids: list[str],
) -> set[str]:
    """批量校验候选附件 ID 是否在截至本轮提问的当前会话消息中实际发送过。"""
    unique_ids = list(dict.fromkeys(aid for aid in candidate_ids if aid))
    if not unique_ids:
        return set()
    statement = (
        select(MessageAttachment.attachment_id)
        .where(
            MessageAttachment.conversation_id == conversation_id,
            col(MessageAttachment.message_id) <= max_user_message_id,
            col(MessageAttachment.attachment_id).in_(unique_ids),
        )
        .distinct()
    )
    return set((await session.exec(statement)).all())


async def resolve_user_message_id_by_position(
    session: AsyncSession,
    conversation_id: str,
    max_user_message_id: int,
    position: int,
) -> int | None:
    """按 1 基正序或负序位置单条查询用户消息主键，不加载全会话消息。"""
    if position == 0:
        return None
    order_col = col(Message.id).asc() if position > 0 else col(Message.id).desc()
    offset = position - 1 if position > 0 else (-position) - 1
    statement = (
        select(Message.id)
        .where(
            Message.conversation_id == conversation_id,
            Message.role == ROLE_USER,
            col(Message.id) <= max_user_message_id,
        )
        .order_by(order_col)
        .offset(offset)
        .limit(1)
    )
    return (await session.exec(statement)).first()


async def count_attachment_analyses(
    session: AsyncSession,
    conversation_id: str,
    *,
    attachment_ids: list[str],
    before_assistant_message_id: int,
) -> dict[str, int]:
    """使用数据库聚合统计各附件在当前轮次之前已完成的有效分析数量，不读取分析正文。"""
    unique_ids = list(dict.fromkeys(attachment_ids))
    if not unique_ids:
        return {}
    statement = (
        select(
            AttachmentAnalysisItem.attachment_id,
            func.count(func.distinct(AttachmentAnalysis.id)),
        )
        .join(AttachmentAnalysis, AttachmentAnalysis.id == AttachmentAnalysisItem.analysis_id)
        .join(Message, AttachmentAnalysis.assistant_message_id == Message.id)
        .where(
            AttachmentAnalysis.conversation_id == conversation_id,
            col(AttachmentAnalysisItem.attachment_id).in_(unique_ids),
            col(AttachmentAnalysis.assistant_message_id) < before_assistant_message_id,
            Message.status == "completed",
        )
        .group_by(AttachmentAnalysisItem.attachment_id)
    )
    rows = (await session.exec(statement)).all()
    return {str(aid): int(cnt) for aid, cnt in rows}


async def list_completed_analyses_bounded(
    session: AsyncSession,
    conversation_id: str,
    *,
    attachment_ids: list[str],
    before_assistant_message_id: int,
    per_attachment_limit: int = 5,
) -> list[tuple[str, AttachmentAnalysis]]:
    """按附件限量读取当前轮次之前最近已完成的有效分析分组，避免单次查询拉取无限正文。"""
    unique_ids = list(dict.fromkeys(attachment_ids))
    if not unique_ids or per_attachment_limit <= 0:
        return []
    ranked = (
        select(
            AttachmentAnalysisItem.attachment_id.label("att_id"),
            AttachmentAnalysis.id.label("analysis_id"),
            func.row_number()
            .over(
                partition_by=AttachmentAnalysisItem.attachment_id,
                order_by=col(AttachmentAnalysis.id).desc(),
            )
            .label("rn"),
        )
        .join(AttachmentAnalysis, AttachmentAnalysis.id == AttachmentAnalysisItem.analysis_id)
        .join(Message, AttachmentAnalysis.assistant_message_id == Message.id)
        .where(
            AttachmentAnalysis.conversation_id == conversation_id,
            col(AttachmentAnalysisItem.attachment_id).in_(unique_ids),
            col(AttachmentAnalysis.assistant_message_id) < before_assistant_message_id,
            Message.status == "completed",
        )
        .subquery()
    )
    statement = (
        select(ranked.c.att_id, AttachmentAnalysis)
        .join(AttachmentAnalysis, AttachmentAnalysis.id == ranked.c.analysis_id)
        .where(ranked.c.rn <= per_attachment_limit)
        .order_by(col(AttachmentAnalysis.id).asc())
    )
    rows = (await session.exec(statement)).all()
    return [(str(att_id), analysis) for att_id, analysis in rows]


async def list_analysis_item_ids(
    session: AsyncSession,
    analysis_ids: list[int],
) -> dict[int, list[str]]:
    """按分析分组主键批量读取精确关联的有序附件 ID 列表。"""
    unique_ids = list(dict.fromkeys(analysis_ids))
    if not unique_ids:
        return {}
    statement = (
        select(AttachmentAnalysisItem.analysis_id, AttachmentAnalysisItem.attachment_id)
        .where(col(AttachmentAnalysisItem.analysis_id).in_(unique_ids))
        .order_by(col(AttachmentAnalysisItem.analysis_id).asc(), col(AttachmentAnalysisItem.position).asc())
    )
    grouped: dict[int, list[str]] = {}
    for analysis_id, attachment_id in (await session.exec(statement)).all():
        grouped.setdefault(int(analysis_id), []).append(str(attachment_id))
    return grouped


async def list_messages_by_ids(
    session: AsyncSession,
    message_ids: Sequence[int],
) -> list[Message]:
    """按主键集合批量读取消息记录，避免服务层直写内联 SQL。"""
    unique_ids = list(dict.fromkeys(message_ids))
    if not unique_ids:
        return []
    statement = select(Message).where(col(Message.id).in_(unique_ids))
    return list((await session.exec(statement)).all())


def _escape_like(value: str) -> str:
    """转义 SQL LIKE 通配符，避免用户输入 % 或 _ 触发非预期模糊匹配。"""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def get_attachment_mention_totals(
    session: AsyncSession,
    conversation_id: str,
    max_user_message_id: int,
) -> tuple[int, int]:
    """统计截至指定提问的会话附件总发送次数与去重附件数。"""
    row = (
        await session.exec(
            select(
                func.count(col(MessageAttachment.id)),
                func.count(func.distinct(MessageAttachment.attachment_id)),
            ).where(
                MessageAttachment.conversation_id == conversation_id,
                col(MessageAttachment.message_id) <= max_user_message_id,
            )
        )
    ).one()
    return int(row[0]), int(row[1])


async def query_attachment_mentions(
    session: AsyncSession,
    *,
    conversation_id: str,
    max_user_message_id: int,
    target_message_id: int | None = None,
    attachment_id: str = "",
    kind: str = "all",
    query: str = "",
    position: int | None = None,
    limit: int = 10,
) -> tuple[int, list[tuple[MessageAttachment, Attachment]]]:
    """按条件分页或按位置查询截至指定提问的已发送附件明细，返回 (命中总数, 结果行)。"""
    filters: list[Any] = [
        MessageAttachment.conversation_id == conversation_id,
        col(MessageAttachment.message_id) <= max_user_message_id,
    ]
    if target_message_id is not None:
        filters.append(MessageAttachment.message_id == target_message_id)
    if attachment_id:
        filters.append(MessageAttachment.attachment_id == attachment_id)
    if kind == "document":
        filters.append(MessageAttachment.attachment_kind != "image")
    elif kind not in {"", "all"}:
        filters.append(MessageAttachment.attachment_kind == kind)
    if query:
        pattern = f"%{_escape_like(query)}%"
        filters.append(or_(
            col(Attachment.filename).ilike(pattern, escape="\\"),
            col(MessageAttachment.message_excerpt).ilike(pattern, escape="\\"),
        ))

    count_stmt = (
        select(func.count(col(MessageAttachment.id)))
        .join(Attachment, Attachment.id == MessageAttachment.attachment_id)
        .where(*filters)
    )
    matched_count = int((await session.exec(count_stmt)).one())
    if matched_count == 0:
        return 0, []

    rows_stmt = (
        select(MessageAttachment, Attachment)
        .join(Attachment, Attachment.id == MessageAttachment.attachment_id)
        .where(*filters)
    )
    if position is not None and position != 0:
        if (position > 0 and position > matched_count) or (position < 0 and -position > matched_count):
            return 0, []
        order_col = col(MessageAttachment.send_seq).asc() if position > 0 else col(MessageAttachment.send_seq).desc()
        offset = position - 1 if position > 0 else (-position) - 1
        rows = list((await session.exec(rows_stmt.order_by(order_col).offset(offset).limit(1))).all())
        return len(rows), rows
    rows = list((await session.exec(rows_stmt.order_by(col(MessageAttachment.send_seq).asc()).limit(limit))).all())
    return matched_count, rows


async def count_attachment_sends(
    session: AsyncSession,
    conversation_id: str,
    max_user_message_id: int,
    attachment_ids: Sequence[str],
) -> dict[str, int]:
    """统计指定附件集合在截至当前提问前的各自发送次数。"""
    unique_ids = list(dict.fromkeys(attachment_ids))
    if not unique_ids:
        return {}
    rows = (
        await session.exec(
            select(
                MessageAttachment.attachment_id,
                func.count(col(MessageAttachment.id)),
            )
            .where(
                MessageAttachment.conversation_id == conversation_id,
                col(MessageAttachment.message_id) <= max_user_message_id,
                col(MessageAttachment.attachment_id).in_(unique_ids),
            )
            .group_by(MessageAttachment.attachment_id)
        )
    ).all()
    return {str(aid): int(cnt) for aid, cnt in rows}


async def delete_analyses_after(
    session: AsyncSession,
    conversation_id: str,
    user_message_id: int,
) -> None:
    """删除重生成成功后被替换的旧回答所关联的分析分组与明细，由调用方提交事务。"""
    target_ids = (
        select(AttachmentAnalysis.id)
        .where(
            AttachmentAnalysis.conversation_id == conversation_id,
            col(AttachmentAnalysis.assistant_message_id) > user_message_id,
        )
    )
    await session.exec(
        delete(AttachmentAnalysisItem).where(col(AttachmentAnalysisItem.analysis_id).in_(target_ids))
    )
    await session.exec(
        delete(AttachmentAnalysis).where(
            AttachmentAnalysis.conversation_id == conversation_id,
            col(AttachmentAnalysis.assistant_message_id) > user_message_id,
        )
    )
    await session.flush()
