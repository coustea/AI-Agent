"""Chat 会话 CRUD、可见历史与工作区产物读取服务。"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import quote

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.config import AppSettings, settings
from app.core.database import utcnow
from app.models import AgentRun, Conversation, RunEvent
from app.repositories import chat as repo
from app.schemas.chat import ActiveRunBrief, ConversationResp, MessageResp, OutputFileResp
from app.services.attachments import attachment_response
from app.services.runs import ConversationBusyError
from app.storage.workspace import list_output_files, resolve_output_file


def to_conversation_resp(
    conversation: Conversation,
    active_run: AgentRun | None = None,
    *,
    cfg: AppSettings = settings,
) -> ConversationResp:
    """将持久化会话模型转换为附带上下文窗口大小与活跃运行摘要的响应 DTO。"""
    response = ConversationResp.model_validate(conversation, from_attributes=True)
    response.context_window = cfg.agent.context.context_window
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
    active_by_conv = {
        run.conversation_id: run
        for run in await repo.list_active_runs(session, user_id)
    }
    return [
        to_conversation_resp(conversation, active_by_conv.get(conversation.id), cfg=cfg)
        for conversation in rows
    ]


async def delete_conversation(
    session: AsyncSession, conversation_id: str, user_id: str,
) -> None:
    """在会话行锁内校验占用并软删除，避免删除与启动任务并发。"""
    conversation = await repo.get_conversation(
        session, conversation_id, user_id, lock=True, include_snapshots=False,
    )
    if await repo.get_active_run(session, conversation_id) is not None:
        raise ConversationBusyError("会话正在运行，请等待本轮结束")
    conversation.deleted_at = utcnow()
    session.add(conversation)
    await session.commit()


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
    """从可见消息、运行关联和持久事件装配历史，不重建隐藏模型消息。"""
    await repo.assert_conversation_access(session, conversation_id, user_id)
    rows = await repo.list_messages(session, conversation_id, limit=limit)
    attachment_ids = [
        block["attachment_id"]
        for row in rows
        for block in row.content
        if isinstance(block, dict) and block.get("type") in {"image", "file"}
    ]
    attachments = await repo.find_attachments(session, conversation_id, attachment_ids)
    by_id = {attachment.id: attachment_response(attachment) for attachment in attachments}
    answer_ids = [row.id for row in rows if row.role == repo.ROLE_ASSISTANT and row.id is not None]
    runs = (
        await session.exec(select(AgentRun).where(AgentRun.assistant_message_id.in_(answer_ids)))
    ).all() if answer_ids else []
    by_answer = {run.assistant_message_id: run for run in runs}
    events: dict[str, list[dict[str, Any]]] = {run.id: [] for run in runs}
    if runs:
        for event in (await session.exec(
            select(RunEvent)
            .where(RunEvent.run_id.in_(events), RunEvent.name.in_(["message", "progress"]))
            .order_by(RunEvent.id)
        )).all():
            if event.name == "message" or event.data.get("phase") == "tool":
                events[event.run_id].append({"name": event.name, "data": event.data})
    messages: list[MessageResp] = []
    for row in rows:
        run = by_answer.get(row.id)
        content = [
            {**block, "attachment": by_id[block["attachment_id"]].model_dump()}
            if isinstance(block, dict)
            and block.get("type") in {"image", "file"}
            and block.get("attachment_id") in by_id
            else block
            for block in row.content
        ]
        messages.append(MessageResp(
            id=row.id,
            role=row.role,
            content=content,
            status=row.status,
            tokens=row.tokens,
            events=events.get(run.id, []) if run else [],
            usage=run.usage if run else None,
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
        for entry in list_output_files(cfg.chat_workspace_dir, user_id, conversation_id)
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
    return resolve_output_file(cfg.chat_workspace_dir, user_id, conversation_id, file_path)
