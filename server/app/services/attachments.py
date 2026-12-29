"""附件上传、查重、下载与消息摘要服务。"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
from pathlib import Path
from uuid import uuid4

from loguru import logger
from sqlalchemy.exc import IntegrityError
from sqlmodel.ext.asyncio.session import AsyncSession

from app.chat_records import AttachmentRecord
from app.core.cancellation import await_uninterruptible
from app.config.config import AppSettings, settings
from app.core.database import utcnow
from app.models import Attachment
from app.repositories import attachments as repo
from app.repositories import conversation as conversation_repo
from app.schemas.chat import AttachmentResp
from app.storage.files import (
    extract_document_to_file,
    get_attachment_kind,
    sanitize_filename,
    validate_upload,
)
from app.storage.workspace import guess_mime, safe_join, write_atomic


def attachment_response(attachment: Attachment | AttachmentRecord) -> AttachmentResp:
    """将附件行或只读记录转换为消息与上传接口共用的响应。"""
    return AttachmentResp(
        id=attachment.id,
        filename=attachment.filename,
        kind=attachment.kind,
        mime=attachment.mime,
        size=attachment.size,
        text_length=attachment.text_length,
        extract_error=attachment.extract_error or "",
        download_url=f"/api/v1/attachments/{attachment.id}/download",
    )


def to_attachment_record(attachment: Attachment) -> AttachmentRecord:
    """将附件行复制为脱离数据库会话的只读记录。"""
    return AttachmentRecord(
        id=attachment.id,
        filename=attachment.filename,
        kind=attachment.kind,
        mime=attachment.mime,
        size=attachment.size,
        stored=attachment.stored_path,
        extracted_path=attachment.extracted_path or None,
        text_length=attachment.text_length,
        extract_error=attachment.extract_error or None,
    )


async def lookup_attachment(
    session: AsyncSession,
    *,
    user_id: str,
    conversation_id: str,
    sha256: str,
) -> AttachmentResp | None:
    """验证会话归属后按用户会话摘要复用附件元数据。"""
    await conversation_repo.assert_conversation_access(session, conversation_id, user_id)
    attachment = await repo.find_attachment_by_hash(
        session, user_id=user_id, conversation_id=conversation_id, sha256=sha256,
    )
    return attachment_response(attachment) if attachment is not None else None


def _extract_into_attachment(
    attachment: Attachment,
    data: bytes,
    workspace_dir: Path,
    *,
    extracted_rel: str,
) -> None:
    """提取文档全文并把派生路径、字数或告警写回附件实体。"""
    written, text_len, err = extract_document_to_file(
        ext=attachment.ext,
        kind=attachment.kind,
        data=data,
        dest_path=safe_join(workspace_dir, extracted_rel),
        temp_dir=workspace_dir / ".temp",
        log_id=attachment.id,
    )
    attachment.extracted_path = extracted_rel if written else ""
    attachment.text_length = text_len if written else 0
    attachment.extract_error = err


async def upload_attachment(
    session: AsyncSession,
    *,
    user_id: str,
    conversation_id: str,
    filename: str,
    data: bytes,
    cfg: AppSettings = settings,
) -> AttachmentResp:
    """上传文件并按用户、会话和摘要唯一保存附件。"""
    await conversation_repo.assert_conversation_access(session, conversation_id, user_id)
    digest = hashlib.sha256(data).hexdigest()
    ext = await asyncio.to_thread(
        validate_upload, filename, data,
        max_bytes=cfg.chat.max_attachment_bytes,
    )
    existing = await repo.find_attachment_by_hash(
        session, user_id=user_id, conversation_id=conversation_id, sha256=digest,
    )
    if existing is not None:
        return attachment_response(existing)

    attachment_id = str(uuid4())
    stored_rel = f"attachments/{digest[:2]}/{digest}{ext}"
    extracted_rel = f"{stored_rel}.md"
    attachment = Attachment(
        id=attachment_id,
        user_id=user_id,
        conversation_id=conversation_id,
        filename=sanitize_filename(filename),
        ext=ext,
        kind=get_attachment_kind(ext),
        mime=guess_mime(filename),
        size=len(data),
        sha256=digest,
        stored_path=stored_rel,
        created_at=utcnow(),
    )
    workspace_dir = safe_join(cfg.chat_workspace_dir, user_id, conversation_id)
    candidate = safe_join(workspace_dir, stored_rel)
    extracted = safe_join(workspace_dir, extracted_rel)
    try:
        await await_uninterruptible(asyncio.to_thread(write_atomic, candidate, data, private=True))
        await await_uninterruptible(
            asyncio.to_thread(
                _extract_into_attachment, attachment, data, workspace_dir,
                extracted_rel=extracted_rel,
            )
        )
        session.add(attachment)
        await session.flush()
        await session.commit()
    except IntegrityError:
        await session.rollback()
        existing = await repo.find_attachment_by_hash(
            session, user_id=user_id, conversation_id=conversation_id, sha256=digest,
        )
        if existing is None:
            raise
        return attachment_response(existing)
    except BaseException:
        await session.rollback()
        for target in (candidate, extracted):
            with contextlib.suppress(OSError):
                target.unlink(missing_ok=True)
        with contextlib.suppress(OSError):
            candidate.parent.rmdir()
        raise
    logger.info(
        "附件已保存 conversation_id={} attachment_id={} size={} sha256={}",
        conversation_id, attachment.id, attachment.size, digest,
    )
    return attachment_response(attachment)


async def get_attachment_file(
    session: AsyncSession,
    *,
    user_id: str,
    attachment_id: str,
    cfg: AppSettings = settings,
) -> tuple[Attachment, Path]:
    """校验附件用户归属并返回物理文件路径。"""
    attachment = await repo.get_attachment_for_user(session, attachment_id, user_id)
    path = safe_join(
        cfg.chat_workspace_dir, user_id, attachment.conversation_id, attachment.stored_path,
    )
    if not await asyncio.to_thread(path.is_file):
        raise FileNotFoundError("附件原件已丢失")
    return attachment, path
