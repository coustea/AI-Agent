"""用户级并发运行数与每日 Token 配额校验及账本累加服务。"""

from __future__ import annotations

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.config import AppSettings, settings
from app.core.database import utcnow
from app.models import AgentRun, UserDailyUsage


class QuotaExceededError(Exception):
    """用户超出并发运行数、日 Token 限额或知识库容量配额异常（映射 HTTP 429）。"""


def utc_today() -> str:
    """返回当前 UTC 日期字符串（YYYY-MM-DD）。"""
    return utcnow().strftime("%Y-%m-%d")


async def check_run_quota(
    session: AsyncSession,
    user_id: str,
    *,
    cfg: AppSettings = settings,
) -> None:
    """校验当前用户活跃运行数与当日累计 Token 是否超出配额。"""
    sec = cfg.security
    # 利用 active_key 非空索引统计当前用户实时并发运行数。
    active_count = int(
        (
            await session.exec(
                select(func.count(col(AgentRun.id))).where(
                    AgentRun.user_id == user_id,
                    col(AgentRun.active_key).is_not(None),
                )
            )
        ).one()
    )
    if active_count >= sec.max_concurrent_runs_per_user:
        raise QuotaExceededError(
            f"当前同时进行的对话任务已达上限（{sec.max_concurrent_runs_per_user} 个），请等待现有任务完成后重试"
        )

    usage = (
        await session.exec(
            select(UserDailyUsage).where(
                UserDailyUsage.user_id == user_id,
                UserDailyUsage.usage_date == utc_today(),
            )
        )
    ).first()
    if usage is not None and usage.total_tokens >= sec.daily_token_limit_per_user:
        raise QuotaExceededError("今日 Token 使用配额已达上限，请明日再试或联系管理员调整配额")


async def record_token_usage(
    session: AsyncSession,
    user_id: str,
    *,
    total_tokens: int,
    cached_tokens: int = 0,
) -> None:
    """在当前业务事务内原子累加用户当日运行次数与 Token 用量。"""
    today = utc_today()
    tokens_delta = max(0, int(total_tokens))
    cached_delta = max(0, int(cached_tokens))
    now = utcnow()

    # 最多两轮：首轮行缺失时用子事务插入，若遇并发唯一键冲突则回滚子事务并在次轮锁定已插入行。
    for _ in range(2):
        row = (
            await session.exec(
                select(UserDailyUsage)
                .where(UserDailyUsage.user_id == user_id, UserDailyUsage.usage_date == today)
                .with_for_update()
            )
        ).first()
        if row is not None:
            row.run_count += 1
            row.total_tokens += tokens_delta
            row.cached_tokens += cached_delta
            row.updated_at = now
            session.add(row)
            await session.flush()
            return
        try:
            async with session.begin_nested():
                session.add(
                    UserDailyUsage(
                        user_id=user_id,
                        usage_date=today,
                        run_count=1,
                        total_tokens=tokens_delta,
                        cached_tokens=cached_delta,
                        updated_at=now,
                    )
                )
                await session.flush()
            return
        except IntegrityError:
            continue
    raise RuntimeError("并发累加用户当日 Token 用量失败")
