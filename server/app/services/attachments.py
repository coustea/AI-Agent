"""附件上传、下载、历史附件只读查询与分析记录持久化服务。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from uuid import uuid4

from loguru import logger
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.agent.harness.context.messages import extract_message_text
from app.agent.runtime.contracts import (
    AttachmentAnalysisDraft,
    AttachmentAnalysisRecord,
    AttachmentMention,
    AttachmentQueryResult,
)
from app.core.config import AppSettings, settings
from app.core.database import utcnow
from app.models import (
    Attachment,
    AttachmentAnalysis,
    AttachmentAnalysisItem,
    Message,
    MessageAttachment,
)
from app.repositories import chat as repo
from app.schemas.chat import AttachmentResp
from app.storage.files import (
    KIND_IMAGE,
    extract_attachment,
    get_attachment_kind,
    get_attachment_path,
    original_matches,
    sanitize_filename,
    validate_upload,
    write_original,
)
from app.storage.workspace import guess_mime, safe_join

AttachmentNotFoundError = repo.AttachmentNotFoundError


def attachment_response(attachment: Attachment) -> AttachmentResp:
    """将附件元数据转换为上传和去重查询共用的响应。"""
    return AttachmentResp(
        id=attachment.id,
        filename=attachment.filename,
        kind=attachment.kind,
        mime=attachment.mime,
        size=attachment.size,
        text_length=attachment.text_length,
        extract_error=attachment.extract_error,
        download_url=f"/api/v1/attachments/{attachment.id}/download",
    )


def _extracted_exists(attachment: Attachment, workspace_dir: Path) -> bool:
    """检查已有提取路径对应的全文文件在磁盘上是否存在。"""
    if not attachment.extracted_path:
        return True
    return safe_join(workspace_dir, attachment.extracted_path).is_file()


def _escape_like(value: str) -> str:
    """转义 SQL LIKE 通配符，避免用户输入 % 或 _ 触发非预期模糊匹配。"""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def lookup_attachment(
    session: AsyncSession,
    *,
    user_id: str,
    conversation_id: str,
    sha256: str,
    size: int,
    cfg: AppSettings = settings,
) -> AttachmentResp | None:
    """先验证会话归属，仅复用当前会话内原件与派生全文均完整的附件。"""
    await repo.assert_conversation_access(session, conversation_id, user_id)
    attachment = await repo.find_attachment_by_hash(session, conversation_id, sha256)
    await session.commit()
    workspace_dir = safe_join(cfg.chat_workspace_dir, user_id, conversation_id)
    if attachment is None or attachment.size != size:
        return None
    if not await asyncio.to_thread(original_matches, attachment, workspace_dir):
        return None
    if not await asyncio.to_thread(_extracted_exists, attachment, workspace_dir):
        return None
    return attachment_response(attachment)


async def upload_attachment(
    session: AsyncSession,
    *,
    user_id: str,
    conversation_id: str,
    filename: str,
    data: bytes,
    sha256: str,
    cfg: AppSettings = settings,
) -> AttachmentResp:
    """校验并保存原件，通过唯一约束收敛同会话内的并发上传。

    Args:
        session: 当前请求会话，提交及回滚由本操作负责。
        user_id: 当前认证用户。
        conversation_id: 已创建的目标会话。
        filename: 原始展示名称，不用于物理文件命名。
        data: 大小受限的原始文件字节。
        sha256: 浏览器计算的摘要，必须与后端重算结果一致。
        cfg: 应用配置快照。

    Returns:
        新附件或复用的原附件；名称、解析缓存和 ID 保持一致。

    Raises:
        InvalidUploadError: 文件格式、大小或摘要不合法。
        repo.ConversationNotFoundError: 会话不存在或不属于当前用户。
    """
    await repo.assert_conversation_access(session, conversation_id, user_id)
    ext = await asyncio.to_thread(
        validate_upload, filename, data, sha256,
        max_bytes=cfg.chat.max_attachment_bytes,
    )
    attachment = await repo.find_attachment_by_hash(session, conversation_id, sha256)
    await session.commit()  # 结束读取事务，磁盘操作不占用数据库连接。
    workspace_dir = safe_join(cfg.chat_workspace_dir, user_id, conversation_id)
    if attachment is not None:
        if not await asyncio.to_thread(original_matches, attachment, workspace_dir):
            await write_original(attachment, data, workspace_dir)
        if not await asyncio.to_thread(_extracted_exists, attachment, workspace_dir):
            await asyncio.to_thread(extract_attachment, attachment, data, workspace_dir)
        return attachment_response(attachment)

    attachment_id = str(uuid4())
    attachment = Attachment(
        id=attachment_id,
        conversation_id=conversation_id,
        filename=sanitize_filename(filename),
        ext=ext,
        kind=get_attachment_kind(ext),
        mime=guess_mime(filename),
        size=len(data),
        sha256=sha256,
        stored=f"attachments/{attachment_id}{ext}",
    )
    candidate = get_attachment_path(attachment, workspace_dir)
    extracted = safe_join(workspace_dir, f"attachments/{attachment_id}.extracted.md")
    try:
        await write_original(attachment, data, workspace_dir)
        # 与原件一样，派生全文创建完成后才发布附件记录。
        extraction = asyncio.create_task(asyncio.to_thread(
            extract_attachment, attachment, data, workspace_dir,
        ))
        try:
            await asyncio.shield(extraction)
        except asyncio.CancelledError:
            await extraction
            raise
        session.add(attachment)
        await session.flush()
        await session.commit()
    except IntegrityError:
        await session.rollback()
        candidate.unlink(missing_ok=True)
        extracted.unlink(missing_ok=True)
        winner = await repo.find_attachment_by_hash(session, conversation_id, sha256)
        if winner is None:
            raise
        await session.commit()
        if not await asyncio.to_thread(original_matches, winner, workspace_dir):
            await write_original(winner, data, workspace_dir)
        if not await asyncio.to_thread(_extracted_exists, winner, workspace_dir):
            await asyncio.to_thread(extract_attachment, winner, data, workspace_dir)
        attachment = winner
    except BaseException:
        candidate.unlink(missing_ok=True)
        extracted.unlink(missing_ok=True)
        await session.rollback()
        raise
    logger.info(
        "附件已保存 conversation_id={} attachment_id={} size={}",
        conversation_id, attachment.id, attachment.size,
    )
    return attachment_response(attachment)


async def get_attachment_file(
    session: AsyncSession,
    *,
    user_id: str,
    attachment_id: str,
    cfg: AppSettings = settings,
) -> tuple[Attachment, Path]:
    """校验附件用户归属并返回物理文件路径供安全下载。"""
    attachment = await repo.get_attachment_for_user(session, attachment_id, user_id)
    path = get_attachment_path(
        attachment,
        safe_join(cfg.chat_workspace_dir, user_id, attachment.conversation_id),
    )
    if not path.is_file():
        raise FileNotFoundError("附件原件已丢失")
    return attachment, path


async def query_conversation_attachments(
    session: AsyncSession,
    *,
    user_id: str,
    conversation_id: str,
    max_user_message_id: int,
    query: str = "",
    kind: str = "all",
    attachment_id: str = "",
    position: int | None = None,
    message_position: int | None = None,
    include_analyses: bool = False,
    limit: int = 10,
    analyses_limit: int = 5,
) -> AttachmentQueryResult:
    """基于 message_attachments 索引查询截至当前提问的已发送附件，按需限量读取分析分组。"""
    await repo.assert_conversation_access(session, conversation_id, user_id)
    clamped_limit = max(1, min(50, limit))
    clamped_analyses_limit = max(1, min(20, analyses_limit))

    # 全会话统计直接走 message_attachments 聚合，不扫描 messages 表。
    totals_row = (await session.exec(
        select(
            func.count(col(MessageAttachment.id)),
            func.count(func.distinct(MessageAttachment.attachment_id)),
        ).where(
            MessageAttachment.conversation_id == conversation_id,
            col(MessageAttachment.message_id) <= max_user_message_id,
        )
    )).one()
    total_sends, total_files = int(totals_row[0]), int(totals_row[1])
    if total_sends == 0:
        return AttachmentQueryResult(total_sends=0, total_files=0, matched_count=0, items=())

    filters: list[Any] = [
        MessageAttachment.conversation_id == conversation_id,
        col(MessageAttachment.message_id) <= max_user_message_id,
    ]
    if message_position is not None and message_position != 0:
        target_message_id = await repo.resolve_user_message_id_by_position(
            session, conversation_id, max_user_message_id, message_position,
        )
        if target_message_id is None:
            return AttachmentQueryResult(
                total_sends=total_sends, total_files=total_files, matched_count=0, items=(),
            )
        filters.append(MessageAttachment.message_id == target_message_id)

    target_id = attachment_id.strip()
    if target_id:
        filters.append(MessageAttachment.attachment_id == target_id)

    normalized_kind = (kind or "all").strip().lower()
    if normalized_kind == "document":
        filters.append(MessageAttachment.attachment_kind != KIND_IMAGE)
    elif normalized_kind not in {"", "all"}:
        filters.append(MessageAttachment.attachment_kind == normalized_kind)

    needle = query.strip()
    if needle:
        pattern = f"%{_escape_like(needle)}%"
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
        return AttachmentQueryResult(
            total_sends=total_sends, total_files=total_files, matched_count=0, items=(),
        )

    rows_stmt = (
        select(MessageAttachment, Attachment)
        .join(Attachment, Attachment.id == MessageAttachment.attachment_id)
        .where(*filters)
    )
    if position is not None and position != 0:
        if (position > 0 and position > matched_count) or (position < 0 and -position > matched_count):
            return AttachmentQueryResult(
                total_sends=total_sends, total_files=total_files, matched_count=0, items=(),
            )
        order_col = col(MessageAttachment.send_seq).asc() if position > 0 else col(MessageAttachment.send_seq).desc()
        offset = position - 1 if position > 0 else (-position) - 1
        limited_rows = list((await session.exec(rows_stmt.order_by(order_col).offset(offset).limit(1))).all())
        matched_count = len(limited_rows)
    else:
        limited_rows = list((await session.exec(
            rows_stmt.order_by(col(MessageAttachment.send_seq).asc()).limit(clamped_limit)
        )).all())

    if not limited_rows:
        return AttachmentQueryResult(
            total_sends=total_sends, total_files=total_files, matched_count=0, items=(),
        )

    matched_attachment_ids = list(dict.fromkeys(att.id for _, att in limited_rows))
    send_count_rows = (await session.exec(
        select(
            MessageAttachment.attachment_id,
            func.count(col(MessageAttachment.id)),
        )
        .where(
            MessageAttachment.conversation_id == conversation_id,
            col(MessageAttachment.message_id) <= max_user_message_id,
            col(MessageAttachment.attachment_id).in_(matched_attachment_ids),
        )
        .group_by(MessageAttachment.attachment_id)
    )).all()
    send_counts = {str(aid): int(cnt) for aid, cnt in send_count_rows}

    # 仅使用数据库聚合统计有效历史分析数量；include_analyses=False 时完全不读取分析正文。
    analysis_counts = await repo.count_attachment_analyses(
        session,
        conversation_id,
        attachment_ids=matched_attachment_ids,
        before_assistant_message_id=max_user_message_id,
    )

    analyses_by_attachment: dict[str, list[AttachmentAnalysisRecord]] = {}
    if include_analyses and any(analysis_counts.values()):
        bounded_pairs = await repo.list_completed_analyses_bounded(
            session,
            conversation_id,
            attachment_ids=matched_attachment_ids,
            before_assistant_message_id=max_user_message_id,
            per_attachment_limit=clamped_analyses_limit,
        )
        analysis_ids = [row.id for _, row in bounded_pairs if row.id is not None]
        related_by_analysis = await repo.list_analysis_item_ids(session, analysis_ids)

        # 仅按需读取未冗余存储提问或正文的关联消息，避免加载无关历史消息。
        needed_msg_ids: set[int] = set()
        for _, row in bounded_pairs:
            if not row.prompt.strip():
                needed_msg_ids.add(row.user_message_id)
            if row.result_text is None:
                needed_msg_ids.add(row.assistant_message_id)
        msg_text_by_id: dict[int, str] = {}
        if needed_msg_ids:
            related_messages = (
                await session.exec(select(Message).where(col(Message.id).in_(list(needed_msg_ids))))
            ).all()
            msg_text_by_id = {
                msg.id: extract_message_text(msg.content).strip()
                for msg in related_messages
                if msg.id is not None
            }

        for att_id, row in bounded_pairs:
            if row.id is None:
                continue
            question_text = row.prompt.strip() or msg_text_by_id.get(row.user_message_id, "")
            result_text = (
                row.result_text
                if row.result_text is not None
                else msg_text_by_id.get(row.assistant_message_id, "")
            )
            related = tuple(related_by_analysis.get(row.id, [att_id]))
            analyses_by_attachment.setdefault(att_id, []).append(
                AttachmentAnalysisRecord(
                    analysis_id=row.id,
                    user_message_id=row.user_message_id,
                    assistant_message_id=row.assistant_message_id,
                    source=row.source,
                    agent=row.agent,
                    scope=row.scope,
                    question=question_text,
                    result=result_text,
                    related_attachment_ids=related,
                    created_at=row.created_at.isoformat(),
                )
            )

    items = tuple(
        AttachmentMention(
            send_index=mention.send_seq,
            kind_index=mention.kind_seq,
            message_id=mention.message_id,
            message_index=mention.message_index,
            block_index=mention.block_index,
            message_excerpt=mention.message_excerpt,
            attachment_id=att.id,
            filename=att.filename,
            kind=att.kind,
            mime=att.mime,
            size=att.size,
            path="/" + att.stored.lstrip("/"),
            extracted_path=("/" + att.extracted_path.lstrip("/")) if att.extracted_path else "",
            text_length=att.text_length,
            extract_error=att.extract_error,
            send_count=send_counts.get(att.id, 0),
            analysis_count=analysis_counts.get(att.id, 0),
            analyses=tuple(analyses_by_attachment.get(att.id, ())) if include_analyses else (),
        )
        for mention, att in limited_rows
    )
    return AttachmentQueryResult(
        total_sends=total_sends,
        total_files=total_files,
        matched_count=matched_count,
        items=items,
    )


async def save_attachment_analyses(
    session: AsyncSession,
    *,
    conversation_id: str,
    user_message_id: int,
    assistant_message_id: int,
    run_id: str,
    drafts: tuple[AttachmentAnalysisDraft, ...],
    allowed_attachment_ids: frozenset[str],
) -> list[AttachmentAnalysis]:
    """在收尾事务内校验归属后持久化附件分析分组及明细，不自行提交事务。"""
    if not drafts or not allowed_attachment_ids:
        return []
    now = utcnow()
    rows: list[AttachmentAnalysis] = []
    seen_groups: set[tuple[object, ...]] = set()
    # 持久化边界与模型输出层执行同一规则：多组 Tutor 分析或任何非 Tutor/review 分析必须带独立结论。
    tutor_model_count = sum(
        1 for draft in drafts if draft.source == "model" and draft.agent == "tutor"
    )
    for draft in drafts:
        raw_ids = draft.attachment_ids
        if not raw_ids or any(not isinstance(aid, str) or not aid.strip() for aid in raw_ids):
            continue
        declared_ids = tuple(dict.fromkeys(aid.strip() for aid in raw_ids))
        # 联合分析必须保持完整来源集合：任一附件不属于截至本轮的已发送集合即拒绝整组，严禁缩集合归档。
        if any(aid not in allowed_attachment_ids for aid in declared_ids):
            continue
        clean_result = (
            draft.result_text.strip()
            if isinstance(draft.result_text, str) and draft.result_text.strip()
            else None
        )
        if clean_result is None and not (
            draft.source == "model" and draft.agent == "tutor" and tutor_model_count == 1
        ):
            continue
        group_key = (
            draft.source,
            draft.agent,
            draft.tool_call_id,
            declared_ids,
            draft.prompt,
            clean_result,
        )
        if group_key in seen_groups:
            continue
        seen_groups.add(group_key)
        row = AttachmentAnalysis(
            conversation_id=conversation_id,
            user_message_id=user_message_id,
            assistant_message_id=assistant_message_id,
            run_id=run_id,
            source=draft.source,
            agent=draft.agent,
            scope="multi" if len(declared_ids) > 1 else "single",
            prompt=draft.prompt,
            result_text=clean_result,
            created_at=now,
        )
        session.add(row)
        await session.flush()
        if row.id is not None:
            for position, aid in enumerate(declared_ids, start=1):
                session.add(AttachmentAnalysisItem(
                    analysis_id=row.id,
                    attachment_id=aid,
                    position=position,
                ))
        rows.append(row)
    return rows
