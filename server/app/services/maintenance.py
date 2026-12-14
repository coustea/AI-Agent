"""后台周期维护任务：清理过期 RunEvent 与超期软删除会话资源。"""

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
from app.models import AgentRun, Conversation, RunEvent
from app.storage.workspace import safe_join


async def cleanup_expired_data(cfg: AppSettings = settings) -> dict[str, int]:
    """清理超期已终结运行的事件流，并物理回收超期软删除会话及其工作区。"""
    now = utcnow()
    event_cutoff = now - timedelta(days=cfg.maintenance.run_event_retention_days)
    conv_cutoff = now - timedelta(days=cfg.maintenance.deleted_conversation_retention_days)
    removed_events = 0
    removed_conversations = 0
    workspace_targets: list[tuple[str, str]] = []

    async with session_scope() as session:
        # 仅回收已终结（active_key 为空）且超出保留期的运行事件，不影响历史对话正文。
        expired_run_ids = list(
            (
                await session.exec(
                    select(AgentRun.id).where(
                        col(AgentRun.active_key).is_(None),
                        col(AgentRun.finished_at).is_not(None),
                        col(AgentRun.finished_at) < event_cutoff,
                    )
                )
            ).all()
        )
        if expired_run_ids:
            result = await session.exec(
                delete(RunEvent).where(col(RunEvent.run_id).in_(expired_run_ids))
            )
            removed_events = int(result.rowcount or 0)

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
            # 批量识别仍存在活跃运行的会话，避免在循环内逐条查询产生 N+1。
            expired_ids = [conv.id for conv in expired_convs]
            active_conv_ids = set(
                (
                    await session.exec(
                        select(AgentRun.active_key).where(col(AgentRun.active_key).in_(expired_ids))
                    )
                ).all()
            )
            for conv in expired_convs:
                if conv.id in active_conv_ids:
                    continue
                workspace_targets.append((conv.user_id, conv.id))
                await session.delete(conv)
                removed_conversations += 1

    # 物理目录清理放在数据库事务提交之后，防止磁盘 I/O 占用连接池或因删除失败回滚主事务。
    for user_id, conv_id in workspace_targets:
        try:
            target = safe_join(cfg.chat_workspace_dir, user_id, conv_id)
            if target.exists():
                await asyncio.to_thread(shutil.rmtree, target, True)
        except Exception as exc:
            logger.warning("清理过期会话工作区失败 conv_id={}；原因：{}", conv_id, error_reason(exc))

    if removed_events or removed_conversations:
        logger.info(
            "后台维护清理完成 expired_run_events={} purged_conversations={}",
            removed_events,
            removed_conversations,
        )
    return {
        "run_events": removed_events,
        "conversations": removed_conversations,
    }


@asynccontextmanager
async def maintenance_loop(cfg: AppSettings = settings) -> AsyncIterator[None]:
    """在应用生命周期内托管后台周期清理协程，退出时自动取消并等待收尾。"""
    interval = max(60, cfg.maintenance.cleanup_interval_hours * 3600)

    async def _loop() -> None:
        """定时触发过期事件与已软删除会话回收，单次异常仅记告警不中断主服务。"""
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
