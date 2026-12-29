"""会话、消息历史入口与工作区产物服务。"""

from __future__ import annotations

import asyncio
import re
import shutil
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from urllib.parse import quote

from loguru import logger
from sqlmodel.ext.asyncio.session import AsyncSession

from app.chat_records import blocks_text
from app.config.config import AppSettings, settings
from app.core.database import utcnow
from app.core.logger import error_reason
from app.models import AgentRun, Conversation
from app.repositories import attachments as attachment_repo
from app.repositories import conversation as repo
from app.repositories import messages as message_repo
from app.repositories import runs as run_repo
from app.schemas.chat import (
    ActiveRunBrief,
    ConversationResp,
    OutputFileResp,
)
from app.storage.workspace import (
    list_output_files,
    resolve_output_file,
    safe_join,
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
    """按最近活跃时间倒序列出会话及其最新活动运行。"""
    conversations = await repo.list_conversations(session, user_id, limit)
    active_runs = await run_repo.list_active_runs(session, user_id)
    active_by_conversation: dict[str, AgentRun] = {}
    for run in active_runs:
        current = active_by_conversation.get(run.conversation_id)
        if current is None or run.created_at > current.created_at:
            active_by_conversation[run.conversation_id] = run
    return [
        to_conversation_resp(
            conversation,
            active_by_conversation.get(conversation.id),
        )
        for conversation in conversations
    ]


async def delete_conversation(
    session: AsyncSession,
    conversation_id: str,
    user_id: str,
    cfg: AppSettings = settings,
) -> None:
    """物理删除会话关联记录，提交后清理工作区目录。"""
    conversation = await repo.get_conversation(session, conversation_id, user_id)
    await run_repo.delete_conversation_runs(
        session,
        user_id=user_id,
        conversation_id=conversation_id,
    )
    await message_repo.delete_conversation_messages(
        session,
        user_id=user_id,
        conversation_id=conversation_id,
    )
    await attachment_repo.delete_conversation_attachments(
        session,
        user_id=user_id,
        conversation_id=conversation_id,
    )
    await session.delete(conversation)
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
    session: AsyncSession,
    conversation_id: str,
    user_id: str,
    title: str,
) -> None:
    """更新当前用户拥有的会话标题。"""
    conversation = await repo.get_conversation(session, conversation_id, user_id)
    conversation.title = title
    conversation.updated_at = utcnow()
    await session.commit()


def seed_initial_title(
    conversation: Conversation,
    content_blocks: Sequence[dict[str, Any]],
    attachment_names: Sequence[str] = (),
) -> None:
    """会话未命名时按首条文本或首个附件名截取初始标题。"""
    if conversation.title.strip():
        return
    excerpt = re.sub(r"\s+", " ", blocks_text(content_blocks)).strip()[:160]
    title_seed = excerpt or (attachment_names[0] if attachment_names else "")
    if title_seed:
        conversation.title = title_seed[:20]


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
