"""附件上传、下载、历史附件只读查询与分析记录持久化服务。"""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path
from uuid import uuid4

from loguru import logger
from sqlalchemy.exc import IntegrityError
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
)
from app.repositories import chat as repo
from app.schemas.chat import AttachmentResp
from app.storage.files import (
    extract_document_to_file,
    file_matches_sha256,
    get_attachment_kind,
    sanitize_filename,
    validate_upload,
)
from app.core.async_utils import await_uninterruptible
from app.storage.workspace import guess_mime, safe_join, write_atomic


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


def _extract_into_attachment(attachment: Attachment, data: bytes, workspace_dir: Path) -> None:
    """调用纯文件层提取文档全文并将派生路径、字数或告警写回附件实体。"""
    extracted_rel = f"attachments/{attachment.id}.extracted.md"
    written, text_len, err = extract_document_to_file(
        ext=attachment.ext,
        kind=attachment.kind,
        data=data,
        dest_path=safe_join(workspace_dir, extracted_rel),
        temp_dir=workspace_dir / ".temp",
        log_id=attachment.id,
    )
    if written:
        attachment.extracted_path = extracted_rel
        attachment.text_length = text_len
        attachment.extract_error = ""
    else:
        # 提取未产出正文时清理旧派生路径，避免继续指向已缺失或过期的缓存文件。
        attachment.extracted_path = ""
        attachment.text_length = 0
        attachment.extract_error = ""
    if err:
        attachment.extract_error = err


async def _ensure_attachment_files(attachment: Attachment, data: bytes, workspace_dir: Path) -> None:
    """补齐已有附件缺失的原件或派生全文文件，确保幂等复用时磁盘完整。"""
    original_path = safe_join(workspace_dir, attachment.stored)
    if not await asyncio.to_thread(
        file_matches_sha256, original_path, expected_size=attachment.size, expected_sha256=attachment.sha256,
    ):
        await await_uninterruptible(asyncio.to_thread(write_atomic, original_path, data, private=True))
    if not await asyncio.to_thread(_extracted_exists, attachment, workspace_dir):
        await asyncio.to_thread(_extract_into_attachment, attachment, data, workspace_dir)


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
    original_path = safe_join(workspace_dir, attachment.stored)
    if not await asyncio.to_thread(
        file_matches_sha256, original_path, expected_size=attachment.size, expected_sha256=attachment.sha256,
    ):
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
    """校验并保存原件，通过唯一约束收敛同会话内的并发上传。"""
    await repo.assert_conversation_access(session, conversation_id, user_id)
    ext = await asyncio.to_thread(
        validate_upload, filename, data, sha256,
        max_bytes=cfg.chat.max_attachment_bytes,
    )
    attachment = await repo.find_attachment_by_hash(session, conversation_id, sha256)
    await session.commit()
    workspace_dir = safe_join(cfg.chat_workspace_dir, user_id, conversation_id)
    if attachment is not None:
        before = (attachment.extracted_path, attachment.text_length, attachment.extract_error)
        await _ensure_attachment_files(attachment, data, workspace_dir)
        if (attachment.extracted_path, attachment.text_length, attachment.extract_error) != before:
            session.add(attachment)
            await session.commit()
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
    candidate = safe_join(workspace_dir, attachment.stored)
    extracted = safe_join(workspace_dir, f"attachments/{attachment_id}.extracted.md")
    try:
        await await_uninterruptible(asyncio.to_thread(write_atomic, candidate, data, private=True))
        await await_uninterruptible(
            asyncio.to_thread(_extract_into_attachment, attachment, data, workspace_dir)
        )
        session.add(attachment)
        await session.flush()
        await session.commit()
    except IntegrityError:
        await session.rollback()
        with contextlib.suppress(OSError):
            candidate.unlink(missing_ok=True)
        with contextlib.suppress(OSError):
            extracted.unlink(missing_ok=True)
        winner = await repo.find_attachment_by_hash(session, conversation_id, sha256)
        if winner is None:
            raise
        await session.commit()
        before = (winner.extracted_path, winner.text_length, winner.extract_error)
        await _ensure_attachment_files(winner, data, workspace_dir)
        if (winner.extracted_path, winner.text_length, winner.extract_error) != before:
            session.add(winner)
            await session.commit()
        attachment = winner
    except BaseException:
        with contextlib.suppress(OSError):
            candidate.unlink(missing_ok=True)
        with contextlib.suppress(OSError):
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
    path = safe_join(
        safe_join(cfg.chat_workspace_dir, user_id, attachment.conversation_id),
        attachment.stored,
    )
    if not await asyncio.to_thread(path.is_file):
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

    total_sends, total_files = await repo.get_attachment_mention_totals(
        session, conversation_id, max_user_message_id,
    )
    if total_sends == 0:
        return AttachmentQueryResult(total_sends=0, total_files=0, matched_count=0, items=())

    target_message_id: int | None = None
    if message_position is not None and message_position != 0:
        target_message_id = await repo.resolve_user_message_id_by_position(
            session, conversation_id, max_user_message_id, message_position,
        )
        if target_message_id is None:
            return AttachmentQueryResult(
                total_sends=total_sends, total_files=total_files, matched_count=0, items=(),
            )

    matched_count, limited_rows = await repo.query_attachment_mentions(
        session,
        conversation_id=conversation_id,
        max_user_message_id=max_user_message_id,
        target_message_id=target_message_id,
        attachment_id=attachment_id.strip(),
        kind=(kind or "all").strip().lower(),
        query=query.strip(),
        position=position,
        limit=clamped_limit,
    )
    if not limited_rows:
        return AttachmentQueryResult(
            total_sends=total_sends, total_files=total_files, matched_count=0, items=(),
        )

    matched_attachment_ids = list(dict.fromkeys(att.id for _, att in limited_rows))
    send_counts = await repo.count_attachment_sends(
        session, conversation_id, max_user_message_id, matched_attachment_ids,
    )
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

        needed_msg_ids: set[int] = set()
        for _, row in bounded_pairs:
            if not row.prompt.strip():
                needed_msg_ids.add(row.user_message_id)
            if row.result_text is None:
                needed_msg_ids.add(row.assistant_message_id)
        related_messages = await repo.list_messages_by_ids(session, list(needed_msg_ids))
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
    tutor_model_count = sum(
        1 for draft in drafts if draft.source == "model" and draft.agent == "tutor"
    )
    for draft in drafts:
        raw_ids = draft.attachment_ids
        if not raw_ids or any(not isinstance(aid, str) or not aid.strip() for aid in raw_ids):
            continue
        declared_ids = tuple(dict.fromkeys(aid.strip() for aid in raw_ids))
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
