"""Chat 会话 CRUD、可见历史与工作区产物读取服务。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from urllib.parse import quote

from sqlmodel.ext.asyncio.session import AsyncSession

from app.agent.runtime.model_gate import get_default_model_runtime
from app.core.config import AppSettings, settings
from app.core.database import utcnow
from app.core.redis import delete_checkpoints
from app.models import AgentRun, Conversation
from app.repositories import chat as repo
from app.schemas.chat import ActiveRunBrief, ConversationResp, MessageResp, OutputFileResp
from app.services.attachments import attachment_response
from app.services.runs import ConversationBusyError
from app.services.usage import fetch_runs_usage
from app.storage.workspace import list_output_files, resolve_output_file


def to_conversation_resp(
    conversation: Conversation,
    active_run: AgentRun | None = None,
    *,
    cfg: AppSettings = settings,
) -> ConversationResp:
    """将持久化会话模型转换为附带上下文窗口大小与活跃运行摘要的响应 DTO。"""
    response = ConversationResp.model_validate(conversation, from_attributes=True)
    response.context_window = get_default_model_runtime().spec.context_window
    if active_run is not None:
        response.active_run = ActiveRunBrief(
            id=active_run.id,
            status=active_run.status,
            action=active_run.action,
            created_at=active_run.created_at,
        )
    return response


async def create_conversation(
    session: AsyncSession,
    user_id: str,
    title: str = "",
    *,
    cfg: AppSettings = settings,
) -> ConversationResp:
    """创建会话并返回带上下文窗口的响应。"""
    conversation = await repo.create_conversation(session, user_id, title)
    await session.commit()
    return to_conversation_resp(conversation, cfg=cfg)


async def list_conversations(
    session: AsyncSession,
    user_id: str,
    limit: int = 50,
    *,
    cfg: AppSettings = settings,
) -> list[ConversationResp]:
    """按最近活跃时间倒序列出当前用户的有效会话。"""
    rows = await repo.list_conversations(session, user_id, limit)
    return [
        to_conversation_resp(conversation, active_run, cfg=cfg)
        for conversation, active_run in rows
    ]


async def delete_conversation(
    session: AsyncSession, conversation_id: str, user_id: str,
) -> None:
    """在会话行锁内校验占用并软删除，避免删除与启动任务并发。"""
    conversation = await repo.get_conversation(
        session, conversation_id, user_id, lock=True, include_snapshots=False,
    )
    if await repo.has_active_run(session, conversation_id):
        raise ConversationBusyError("会话正在运行，请等待本轮结束")
    conversation.deleted_at = utcnow()
    session.add(conversation)
    await session.commit()
    await delete_checkpoints([conversation_id])


async def rename_conversation(
    session: AsyncSession, conversation_id: str, user_id: str, title: str,
) -> None:
    """校验归属和标题，在业务事务中更新会话标题。"""
    clean = title.strip()
    if not clean:
        raise ValueError("标题不能为空")
    conversation = await repo.get_conversation(
        session, conversation_id, user_id, include_snapshots=False,
    )
    conversation.title = clean[:200]
    conversation.updated_at = utcnow()
    session.add(conversation)
    await session.commit()


async def list_messages(
    session: AsyncSession,
    conversation_id: str,
    user_id: str,
    limit: int = 0,
) -> list[MessageResp]:
    """从可见消息、运行关联和持久事件装配历史，并按 run_id 批量填充最终助手消息 Usage。"""
    await repo.assert_conversation_access(session, conversation_id, user_id)
    rows = await repo.list_messages(session, conversation_id, limit=limit)
    attachment_ids = [
        aid for row in rows for aid in repo.extract_attachment_ids(row.content)
    ]
    attachments = await repo.find_attachments(session, conversation_id, attachment_ids)
    by_id = {attachment.id: attachment_response(attachment) for attachment in attachments}
    answer_ids = [row.id for row in rows if row.role == repo.ROLE_ASSISTANT and row.id is not None]
    by_answer = await repo.list_runs_by_answer_ids(session, answer_ids)
    # 仅运行绑定的最终助手消息需要展示 Run 累计 Usage，按 run_id 批量查询网关（客户端自动分批）。
    usage_run_ids = [
        run.id
        for row in rows
        if row.role == repo.ROLE_ASSISTANT
        and (run := by_answer.get(row.id)) is not None
        and row.id == run.assistant_message_id
    ]
    usage_by_run = await fetch_runs_usage(usage_run_ids)
    messages: list[MessageResp] = []
    for row in rows:
        run = by_answer.get(row.id)
        content = [
            {**block, "attachment": by_id[block["attachment_id"]].model_dump()}
            if repo.is_attachment_block(block) and block["attachment_id"] in by_id
            else block
            for block in row.content
        ]
        is_final_answer = (
            run is not None
            and row.role == repo.ROLE_ASSISTANT
            and row.id == run.assistant_message_id
        )
        messages.append(MessageResp(
            id=row.id,
            role=row.role,
            content=content,
            status=row.status,
            events=list(run.timeline) if run and run.timeline else [],
            # 一个 Run 只在其唯一最终助手消息上展示一次累计 Usage；用户与中间消息不带。
            usage=usage_by_run.get(run.id) if is_final_answer and run is not None else None,
            elapsed_ms=run.elapsed_ms if run else 0,
            run_id=run.id if run else None,
            error=run.error if run else "",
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
            path=entry.path,
            size=entry.size,
            modified_at=entry.modified_at,
            download_url=(
                f"/api/v1/conversations/{quote(conversation_id, safe='')}"
                f"/outputs/{quote(entry.path, safe='/')}"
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
