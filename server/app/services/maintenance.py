"""后台周期维护任务：物理回收超期软删除会话、运行记录、工作区与对应 Redis 键。"""

from __future__ import annotations

import asyncio
import contextlib
import shutil
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta

from loguru import logger
from sqlalchemy import delete
from sqlmodel import col, select

from app.core.config import AppSettings, settings
from app.core.database import session_scope, utcnow
from app.core.logger import error_reason, log_exception
from app.core.redis import delete_checkpoints, delete_run_streams
from app.models import AgentRun, Conversation
from app.repositories import chat as repo
from app.storage.workspace import safe_join


async def cleanup_expired_data(cfg: AppSettings = settings) -> dict[str, int]:
    """物理回收超期软删除会话、关联运行记录、磁盘工作区与 Redis 事件流/断点。"""
    now = utcnow()
    conv_cutoff = now - timedelta(days=cfg.maintenance.deleted_conversation_retention_days)
    removed_conversations = 0
    workspace_targets: list[tuple[str, str]] = []
    purged_run_ids: list[str] = []

    async with session_scope() as session:
        expired_convs = list(
            (
                await session.exec(
                    select(Conversation).where(
                        col(Conversation.deleted_at).is_not(None),
                        col(Conversation.deleted_at) < conv_cutoff,
                    )
                )
            ).all()
        )
        if expired_convs:
            expired_ids = [conv.id for conv in expired_convs]
            active_conv_ids = await repo.find_active_conversation_ids(session, expired_ids)
            purge_convs = [conv for conv in expired_convs if conv.id not in active_conv_ids]
            purge_conv_ids = [conv.id for conv in purge_convs]
            if purge_conv_ids:
                purged_run_ids = list(
                    (
                        await session.exec(
                            select(AgentRun.id).where(col(AgentRun.conversation_id).in_(purge_conv_ids))
                        )
                    ).all()
                )
                await session.exec(
                    delete(AgentRun).where(col(AgentRun.conversation_id).in_(purge_conv_ids))
                )
            for conv in purge_convs:
                workspace_targets.append((conv.user_id, conv.id))
                await session.delete(conv)
                removed_conversations += 1

    # 物理目录与 Redis 清理放在数据库事务提交之后，避免外部 I/O 占用连接池或回滚主事务。
    if workspace_targets:
        await delete_checkpoints([conv_id for _, conv_id in workspace_targets])
    if purged_run_ids:
        await delete_run_streams(purged_run_ids)
    for user_id, conv_id in workspace_targets:
        try:
            target = safe_join(cfg.chat_workspace_dir, user_id, conv_id)
            if target.exists():
                await asyncio.to_thread(shutil.rmtree, target, True)
        except Exception as exc:
            logger.warning("清理过期会话工作区失败 conv_id={}；原因：{}", conv_id, error_reason(exc))

    if removed_conversations:
        logger.info("后台维护清理完成 purged_conversations={}", removed_conversations)
    return {"conversations": removed_conversations}


@asynccontextmanager
async def maintenance_loop(cfg: AppSettings = settings) -> AsyncIterator[None]:
    """在应用生命周期内托管后台周期清理协程，退出时自动取消并等待收尾。"""
    interval = max(60, cfg.maintenance.cleanup_interval_hours * 3600)

    async def _loop() -> None:
        """定时回收超期软删除会话与对应 Redis/磁盘资源，单次异常仅记告警不中断主服务。"""
        while True:
            await asyncio.sleep(interval)
            try:
                await cleanup_expired_data(cfg)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log_exception(exc, "后台维护清理失败；原因：{}", error_reason(exc), level="WARNING")

    task = asyncio.create_task(_loop(), name="mentorly-maintenance")
    try:
        yield
    finally:
        if not task.done():
            task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
