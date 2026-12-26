"""Chat 会话、消息历史、附件元数据与工作区产物服务。"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import shutil
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

from loguru import logger
from sqlalchemy.exc import IntegrityError
from sqlmodel.ext.asyncio.session import AsyncSession

from app.chat_records import AttachmentRecord, ROLE_ASSISTANT
from app.core.cancellation import await_uninterruptible
from app.core.config import AppSettings, settings
from app.core.database import utcnow
from app.core.logger import error_reason
from app.models import AgentRun, Attachment, Conversation
from app.repositories import chat as repo
from app.schemas.chat import (
    ActiveRunBrief,
    AttachmentResp,
    ContentBlockResp,
    ConversationResp,
    MessageResp,
    OutputFileResp,
)
from app.storage.files import (
    extract_document_to_file,
    get_attachment_kind,
    sanitize_filename,
    validate_upload,
)
from app.storage.workspace import (
    guess_mime,
    list_output_files,
    resolve_output_file,
    safe_join,
    write_atomic,
)


def to_conversation_resp(
    conversation: Conversation,
    active_run: AgentRun | None = None,
) -> ConversationResp:
    """将会话与未结束的运行摘要转换为响应 DTO。"""
    response = ConversationResp.model_validate(conversation, from_attributes=True)
    if active_run is not None:
        response.active_run = ActiveRunBrief(
            id=active_run.id,
            turn_id=active_run.turn_id,
            status=active_run.status,
            action=active_run.action,
            created_at=active_run.created_at,
        )
    return response


async def create_conversation(
    session: AsyncSession,
    user_id: str,
) -> ConversationResp:
    """创建未命名会话并返回持久化响应。"""
    conversation = await repo.create_conversation(session, user_id)
    await session.commit()
    return to_conversation_resp(conversation)


async def list_conversations(
    session: AsyncSession,
    user_id: str,
    limit: int = 50,
) -> list[ConversationResp]:
    """按最近活跃时间倒序列出当前用户的有效会话。"""
    rows = await repo.list_conversations(session, user_id, limit)
    return [to_conversation_resp(conversation, active_run) for conversation, active_run in rows]


async def delete_conversation(
    session: AsyncSession,
    conversation_id: str,
    user_id: str,
    cfg: AppSettings = settings,
) -> None:
    """物理删除会话关联记录，提交后清理工作区目录。"""
    await repo.delete_conversation(session, conversation_id, user_id)
    await session.commit()
    try:
        target = safe_join(cfg.chat_workspace_dir, user_id, conversation_id)
        if await asyncio.to_thread(target.exists):
            await asyncio.to_thread(shutil.rmtree, target)
    except Exception as exc:
        logger.warning(
            "清理已删除会话工作区失败 conv_id={}；原因：{}",
            conversation_id, error_reason(exc),
        )


async def rename_conversation(
    session: AsyncSession, conversation_id: str, user_id: str, title: str,
) -> None:
    """更新当前用户拥有的会话标题。"""
    await repo.rename_conversation(session, conversation_id, user_id, title)
    await session.commit()


def attachment_response(attachment: Attachment | AttachmentRecord) -> AttachmentResp:
    """将附件行或只读记录转换为上传、查重和消息展示共用的响应。"""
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


async def list_messages(
    session: AsyncSession,
    conversation_id: str,
    user_id: str,
    limit: int = 0,
) -> list[MessageResp]:
    """读取事实消息，按内容块顺序内联附件元数据并补齐失败运行错误。"""
    await repo.assert_conversation_access(session, conversation_id, user_id)
    history = await repo.load_latest_history(
        session, user_id=user_id, conversation_id=conversation_id,
    )
    rows = list(history.messages)
    if limit > 0:
        rows = rows[-limit:]
    failed_run_ids = [
        row.run_id
        for row in rows
        if row.role == ROLE_ASSISTANT and row.status in {"failed", "interrupted"} and row.run_id
    ]
    run_errors = await repo.find_run_errors(session, failed_run_ids)
    messages: list[MessageResp] = []
    for row in rows:
        run_error, run_error_code = (
            run_errors.get(row.run_id, ("", ""))
            if row.role == ROLE_ASSISTANT and row.status in {"failed", "interrupted"}
            else ("", "")
        )
        blocks: list[ContentBlockResp] = []
        for block in row.content_blocks:
            block_type = str(block.get("type") or "")
            if block_type == "text":
                blocks.append(ContentBlockResp(type="text", text=str(block.get("text") or "")))
                continue
            attachment_id = str(block.get("attachment_id") or "")
            record = history.attachments.get(attachment_id)
            blocks.append(ContentBlockResp(
                type="image" if block_type == "image" else "file",
                attachment_id=attachment_id,
                attachment=attachment_response(record) if record is not None else None,
            ))
        messages.append(MessageResp(
            id=row.id,
            turn_id=row.turn_id,
            role=row.role,
            content_blocks=blocks,
            thinking=row.thinking,
            tool_calls=list(row.tool_calls),
            tool_call_id=row.tool_call_id,
            tool_name=row.tool_name,
            status=row.status,
            run_id=row.run_id,
            run_error=run_error,
            run_error_code=run_error_code,
            created_at=row.created_at,
        ))
    return messages


async def list_outputs(
    session: AsyncSession,
    *,
    user_id: str,
    conversation_id: str,
    cfg: AppSettings = settings,
) -> list[OutputFileResp]:
    """校验会话归属后列出 output 目录内的全部可下载成品。"""
    await repo.assert_conversation_access(session, conversation_id, user_id)
    entries = await asyncio.to_thread(
        list_output_files, cfg.chat_workspace_dir, user_id, conversation_id,
    )
    return [
        OutputFileResp(
            name=entry.name,
            size=entry.size,
            modified_at=entry.modified_at,
            download_url=(
                f"/api/v1/conversations/{quote(conversation_id, safe='')}"
                f"/outputs/{quote(entry.name, safe='/')}"
            ),
        )
        for entry in entries
    ]


async def get_output_file(
    session: AsyncSession,
    *,
    user_id: str,
    conversation_id: str,
    file_path: str,
    cfg: AppSettings = settings,
) -> Path:
    """校验会话归属与安全路径后返回成品物理路径。"""
    await repo.assert_conversation_access(session, conversation_id, user_id)
    return await asyncio.to_thread(
        resolve_output_file, cfg.chat_workspace_dir, user_id, conversation_id, file_path,
    )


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


async def lookup_attachment(
    session: AsyncSession,
    *,
    user_id: str,
    conversation_id: str,
    sha256: str,
) -> AttachmentResp | None:
    """验证会话归属后按用户会话摘要复用文件元数据。"""
    await repo.assert_conversation_access(session, conversation_id, user_id)
    attachment = await repo.find_attachment_by_hash(
        session, user_id=user_id, conversation_id=conversation_id, sha256=sha256,
    )
    return attachment_response(attachment) if attachment is not None else None


async def upload_attachment(
    session: AsyncSession,
    *,
    user_id: str,
    conversation_id: str,
    filename: str,
    data: bytes,
    cfg: AppSettings = settings,
) -> AttachmentResp:
    """上传文件并按 (user_id, conversation_id, sha256) 唯一保存文件实体。"""
    await repo.assert_conversation_access(session, conversation_id, user_id)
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
    """校验附件用户归属并返回物理文件路径供安全下载。"""
    attachment = await repo.get_attachment_for_user(session, attachment_id, user_id)
    path = safe_join(
        cfg.chat_workspace_dir, user_id, attachment.conversation_id, attachment.stored_path,
    )
    if not await asyncio.to_thread(path.is_file):
        raise FileNotFoundError("附件原件已丢失")
    return attachment, path
