"""Chat 会话、消息历史、附件消息组装与工作区产物服务。"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import shutil
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

from loguru import logger
from sqlmodel.ext.asyncio.session import AsyncSession

from app.agent.execution.contracts import AttachmentMention
from app.core.cancellation import await_uninterruptible
from app.core.config import AppSettings, settings
from app.core.logger import error_reason
from app.models import AgentRun, Attachment, Conversation
from app.repositories import chat as repo
from app.schemas.chat import (
    ActiveRunBrief,
    AttachmentRefResp,
    AttachmentResp,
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
            conversation_id,
            error_reason(exc),
        )


async def rename_conversation(
    session: AsyncSession, conversation_id: str, user_id: str, title: str,
) -> None:
    """更新当前用户拥有的会话标题。"""
    await repo.rename_conversation(session, conversation_id, user_id, title)
    await session.commit()


async def list_messages(
    session: AsyncSession,
    conversation_id: str,
    user_id: str,
    limit: int = 0,
) -> list[MessageResp]:
    """读取事实消息，并按轮次补充已发送附件引用。"""
    await repo.assert_conversation_access(session, conversation_id, user_id)
    rows = await repo.list_messages(
        session, user_id=user_id, conversation_id=conversation_id, limit=limit,
    )
    turn_ids = list(dict.fromkeys(row.turn_id for row in rows if row.role == repo.ROLE_USER))
    attachment_rows = await repo.list_sent_attachments(
        session, user_id=user_id, conversation_id=conversation_id, turn_ids=turn_ids,
    )
    attachments_by_id = {
        row.id: attachment_response(row) for row in attachment_rows
    }
    refs_by_turn: dict[int, list[AttachmentRefResp]] = {}
    for row in attachment_rows:
        if row.block_index is None:
            continue
        refs_by_turn.setdefault(row.turn_id, []).append(AttachmentRefResp(
            block_index=int(row.block_index),
            text_offset=int(row.text_offset),
            attachment=attachments_by_id[row.id],
        ))
    failed_run_ids = [
        row.run_id
        for row in rows
        if row.role == repo.ROLE_ASSISTANT and row.status in {"failed", "interrupted"} and row.run_id
    ]
    run_errors = await repo.find_run_errors(session, failed_run_ids)
    messages: list[MessageResp] = []
    for row in rows:
        assert row.id is not None
        run_error, run_error_code = (
            run_errors.get(row.run_id, ("", ""))
            if row.role == repo.ROLE_ASSISTANT and row.status in {"failed", "interrupted"}
            else ("", "")
        )
        messages.append(MessageResp(
            id=int(row.id),
            turn_id=row.turn_id,
            role=row.role,
            content=row.content,
            thinking=row.thinking,
            attachments=refs_by_turn.get(row.turn_id, []) if row.role == repo.ROLE_USER else [],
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


def attachment_response(attachment: Attachment) -> AttachmentResp:
    """将附件行转换为上传、查重和消息引用共用的响应。"""
    return AttachmentResp(
        id=attachment.id,
        turn_id=attachment.turn_id,
        filename=attachment.filename,
        kind=attachment.kind,
        mime=attachment.mime,
        size=attachment.size,
        text_length=attachment.text_length,
        extract_error=attachment.extract_error,
        download_url=f"/api/v1/attachments/{attachment.id}/download",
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
    turn_id: int | None = None,
    cfg: AppSettings = settings,
) -> AttachmentResp:
    """上传文件并按草稿轮次保存附件记录；首次上传可创建草稿轮次。"""
    await repo.assert_conversation_access(session, conversation_id, user_id)
    digest = hashlib.sha256(data).hexdigest()
    ext = await asyncio.to_thread(
        validate_upload, filename, data,
        max_bytes=cfg.chat.max_attachment_bytes,
    )
    reuse = await repo.find_attachment_by_hash(
        session, user_id=user_id, conversation_id=conversation_id, sha256=digest,
    )
    if turn_id is None:
        pending = await repo.find_pending_by_hash(
            session, user_id=user_id, conversation_id=conversation_id, sha256=digest,
        )
        if pending is not None:
            return attachment_response(pending)
        turn = await repo.create_turn(
            session, user_id=user_id, conversation_id=conversation_id,
        )
        assert turn.id is not None
        turn_id = turn.id
    else:
        await repo.ensure_draft_turn(
            session, user_id=user_id, conversation_id=conversation_id, turn_id=turn_id,
        )
    pending = await repo.find_pending_attachment(
        session, user_id=user_id, conversation_id=conversation_id,
        turn_id=turn_id, sha256=digest,
    )
    if pending is not None:
        await session.commit()
        return attachment_response(pending)

    attachment_id = str(uuid4())
    clean_filename = sanitize_filename(filename)
    attachment = Attachment(
        id=attachment_id,
        user_id=user_id,
        conversation_id=conversation_id,
        turn_id=turn_id,
        filename=clean_filename,
        ext=ext,
        kind=get_attachment_kind(ext),
        mime=guess_mime(filename),
        size=len(data),
        sha256=digest,
        stored_path="",
        block_index=None,
        text_offset=0,
    )
    workspace_dir = safe_join(cfg.chat_workspace_dir, user_id, conversation_id)
    if reuse is not None:
        attachment.stored_path = reuse.stored_path
        attachment.extracted_path = reuse.extracted_path
        attachment.text_length = reuse.text_length
        attachment.extract_error = reuse.extract_error
        session.add(attachment)
        await session.flush()
        await session.commit()
        logger.info(
            "附件已关联 conversation_id={} attachment_id={} turn_id={}",
            conversation_id, attachment.id, turn_id,
        )
        return attachment_response(attachment)

    attachment.stored_path = f"attachments/{attachment_id}{ext}"
    extracted_rel = f"attachments/{attachment_id}.extracted.md"
    candidate = safe_join(workspace_dir, attachment.stored_path)
    extracted = safe_join(workspace_dir, extracted_rel)

    def discard_candidates() -> None:
        """只清理本次新建但未提交的原件与提取缓存文件。"""
        for target in (candidate, extracted):
            with contextlib.suppress(OSError):
                target.unlink(missing_ok=True)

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
    except BaseException:
        await session.rollback()
        discard_candidates()
        raise
    logger.info(
        "附件已保存 conversation_id={} attachment_id={} turn_id={} size={}",
        conversation_id, attachment.id, turn_id, attachment.size,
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


async def list_conversation_attachments(
    session: AsyncSession,
    *,
    user_id: str,
    conversation_id: str,
    max_turn_id: int,
) -> tuple[AttachmentMention, ...]:
    """列出截至指定轮次的全部已发送附件，按轮次和内容块顺序返回。"""
    await repo.assert_conversation_access(session, conversation_id, user_id)
    attachments = await repo.list_sent_attachments(
        session, user_id=user_id, conversation_id=conversation_id,
        max_turn_id=max_turn_id,
    )
    turn_ids = await repo.list_turn_user_message_ids(
        session, user_id=user_id, conversation_id=conversation_id,
        max_turn_id=max_turn_id,
    )
    message_index_by_turn = {
        turn_id: index for index, turn_id in enumerate(turn_ids, start=1)
    }
    mentions: list[AttachmentMention] = []
    send_index = 0
    for attachment in attachments:
        send_index += 1
        mentions.append(AttachmentMention(
            send_index=send_index,
            message_index=message_index_by_turn.get(attachment.turn_id, 0),
            attachment_id=attachment.id,
            filename=attachment.filename,
            kind=attachment.kind,
            path="/" + (attachment.extracted_path or attachment.stored_path).lstrip("/"),
        ))
    return tuple(mentions)
