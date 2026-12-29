"""Agent 运行表数据库访问。"""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import delete, update
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.database import utcnow
from app.models import AgentRun

ACTIVE_RUN_STATUSES = ("queued", "running")


class RunNotFoundError(Exception):
    """运行不存在或不属于当前用户。"""


async def create_run(
    session: AsyncSession,
    *,
    user_id: str,
    conversation_id: str,
    turn_id: int,
    action: str,
) -> AgentRun:
    """创建排队中的运行并刷新主键。"""
    run = AgentRun(
        user_id=user_id,
        conversation_id=conversation_id,
        turn_id=turn_id,
        action=action,
        created_at=utcnow(),
    )
    session.add(run)
    await session.flush()
    return run


async def get_owned_run(
    session: AsyncSession,
    user_id: str,
    run_id: str,
) -> AgentRun:
    """按用户归属读取运行。"""
    statement = select(AgentRun).where(
        AgentRun.id == run_id,
        AgentRun.user_id == user_id,
    )
    run = (await session.exec(statement)).first()
    if run is None:
        raise RunNotFoundError("运行不存在")
    return run


async def list_active_runs(session: AsyncSession, user_id: str) -> list[AgentRun]:
    """读取用户的活动运行快照。"""
    statement = select(AgentRun).where(
        AgentRun.user_id == user_id,
        col(AgentRun.status).in_(ACTIVE_RUN_STATUSES),
    )
    return list((await session.exec(statement)).all())


async def has_active_run_for_turn(
    session: AsyncSession,
    *,
    user_id: str,
    conversation_id: str,
    turn_id: int,
) -> bool:
    """判断同一轮次是否已有排队或执行中的运行。"""
    row = (await session.exec(
        select(AgentRun.id).where(
            AgentRun.user_id == user_id,
            AgentRun.conversation_id == conversation_id,
            AgentRun.turn_id == turn_id,
            col(AgentRun.status).in_(ACTIVE_RUN_STATUSES),
        ).limit(1)
    )).first()
    return row is not None


async def find_run_errors(
    session: AsyncSession,
    run_ids: Sequence[str],
) -> dict[str, tuple[str, str]]:
    """批量读取运行错误文本与错误码。"""
    unique_ids = list(dict.fromkeys(run_id for run_id in run_ids if run_id))
    if not unique_ids:
        return {}
    statement = select(AgentRun.id, AgentRun.error, AgentRun.error_code).where(
        col(AgentRun.id).in_(unique_ids)
    )
    rows = (await session.exec(statement)).all()
    return {
        run_id: (error, error_code)
        for run_id, error, error_code in rows
        if error or error_code
    }


async def claim_run(
    session: AsyncSession,
    run_id: str,
) -> AgentRun | None:
    """领取活动运行并转为执行中；不存在或已结束时返回空。"""
    run = (await session.exec(
        select(AgentRun).where(AgentRun.id == run_id).with_for_update()
    )).first()
    if run is None or run.status not in ACTIVE_RUN_STATUSES:
        return None
    run.status = "running"
    session.add(run)
    await session.flush()
    return run


async def finalize_run(
    session: AsyncSession,
    run_id: str,
    *,
    status: str,
    error: str,
    error_code: str = "",
    input_tokens: int = 0,
    output_tokens: int = 0,
    reasoning_tokens: int = 0,
    cached_tokens: int = 0,
) -> tuple[AgentRun | None, bool]:
    """带活动状态检查地写入运行终态与 Token 统计并返回是否发生状态转移。"""
    run = (await session.exec(
        select(AgentRun).where(AgentRun.id == run_id).with_for_update()
    )).first()
    if run is None:
        return None, False
    if run.status not in ACTIVE_RUN_STATUSES:
        return run, False
    run.status = status
    run.error = error
    run.error_code = error_code
    run.input_tokens = input_tokens
    run.output_tokens = output_tokens
    run.reasoning_tokens = reasoning_tokens
    run.cached_tokens = cached_tokens
    run.finished_at = utcnow()
    session.add(run)
    await session.flush()
    return run, True


async def mark_orphaned_runs_interrupted(session: AsyncSession) -> int:
    """服务启动时结束上次进程遗留的未完成运行。"""
    result = await session.exec(
        update(AgentRun)
        .where(col(AgentRun.status).in_(ACTIVE_RUN_STATUSES))
        .values(
            status="interrupted",
            error="服务已重启；未自动重放命令",
            error_code="service_interrupted",
            finished_at=utcnow(),
        )
    )
    await session.flush()
    return int(result.rowcount or 0)


async def delete_conversation_runs(
    session: AsyncSession,
    *,
    user_id: str,
    conversation_id: str,
) -> None:
    """删除会话关联的全部运行记录。"""
    await session.exec(delete(AgentRun).where(
        AgentRun.user_id == user_id,
        AgentRun.conversation_id == conversation_id,
    ))
    await session.flush()
