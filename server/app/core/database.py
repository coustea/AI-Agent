"""数据库异步引擎、UTC 时间列类型与会话管理。"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncGenerator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import datetime, timezone
from typing import Any

from loguru import logger
from sqlalchemy import DateTime, text
from sqlalchemy.dialects import mysql
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.types import TypeDecorator
from sqlmodel import SQLModel
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.cancellation import await_uninterruptible
from app.config.config import settings


def utcnow() -> datetime:
    """返回当前 UTC aware 时间。"""
    return datetime.now(timezone.utc)


class UtcDateTime(TypeDecorator):
    """统一按 UTC 存取的 datetime 列（MySQL 使用 DATETIME(6)）。"""

    impl = DateTime
    cache_ok = True

    def load_dialect_impl(self, dialect: Any) -> Any:
        """按数据库方言返回对应 datetime 类型。"""
        if dialect.name == "mysql":
            return dialect.type_descriptor(mysql.DATETIME(fsp=6))
        return dialect.type_descriptor(DateTime(timezone=True))

    def process_bind_param(self, value: datetime | None, dialect: Any) -> datetime | None:
        """写入前归一化为 UTC，MySQL 去除 tzinfo。"""
        if value is None:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        value = value.astimezone(timezone.utc)
        if dialect.name == "mysql":
            return value.replace(tzinfo=None)
        return value

    def process_result_value(self, value: datetime | None, dialect: Any) -> datetime | None:
        """读出时统一补齐 UTC tzinfo。"""
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)


def _create_engine(url: str) -> AsyncEngine:
    """按连接串构造异步引擎；MySQL 固定连接时区并依赖 pool_recycle。"""
    if url.startswith("sqlite"):
        return create_async_engine(url, echo=settings.db_echo, hide_parameters=True)
    # 禁用 pool_pre_ping 以规避 SQLAlchemy 2.0.49 与 aiomysql 签名冲突，由 pool_recycle 兜底。
    return create_async_engine(
        url,
        echo=settings.db_echo,
        hide_parameters=True,
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        pool_recycle=settings.db_pool_recycle,
        connect_args={
            "init_command": "SET time_zone='+00:00'",
            "charset": "utf8mb4",
        },
    )


if not settings.db_url:
    raise RuntimeError("database.url is required in server/config.yaml")

engine: AsyncEngine = _create_engine(settings.db_url)


async def init_db() -> None:
    """验证数据库连通性并创建缺失的数据表。"""
    from app import models as _models  # noqa: F401

    await check_db_ready()
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    logger.info("数据库连通性校验与表结构初始化完成")


async def close_db() -> None:
    """释放应用生命周期持有的数据库连接池。"""
    await engine.dispose()


async def check_db_ready() -> None:
    """执行轻量级 SELECT 1 探活查询。"""
    async with engine.connect() as conn:
        await conn.execute(text("SELECT 1"))


@asynccontextmanager
async def _open_session(*, commit: bool) -> AsyncGenerator[AsyncSession, None]:
    """统一管理 AsyncSession 生命周期，并在屏蔽取消下安全回滚与释放连接。"""
    session = AsyncSession(engine, expire_on_commit=False)
    try:
        yield session
        if commit:
            # 提交过程不可被取消打断，避免 SQLAlchemy 绿色线程中断后遗留数据库写锁。
            await await_uninterruptible(session.commit())
    except asyncio.CancelledError:
        # 客户端断连或任务取消可能中断进行中的 aiomysql 查询；先回滚释放事务锁，再销毁受损连接。
        with contextlib.suppress(DBAPIError, OSError, RuntimeError, asyncio.CancelledError):
            await await_uninterruptible(session.rollback())
        with contextlib.suppress(DBAPIError, OSError, RuntimeError, asyncio.CancelledError):
            await await_uninterruptible(session.invalidate())
        raise
    except Exception:
        with contextlib.suppress(DBAPIError, OSError, RuntimeError):
            await await_uninterruptible(session.rollback())
        raise
    finally:
        with contextlib.suppress(DBAPIError, OSError, RuntimeError):
            await await_uninterruptible(session.close())


async def get_session() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI 请求级依赖注入会话（expire_on_commit=False，不自动提交）。"""
    async with _open_session(commit=False) as session:
        yield session


def session_scope() -> AbstractAsyncContextManager[AsyncSession]:
    """显式短生命周期写事务会话：正常退出提交，异常安全回滚。"""
    return _open_session(commit=True)


def readonly_session() -> AbstractAsyncContextManager[AsyncSession]:
    """显式短生命周期只读会话：不发起多余 COMMIT，取消时安全释放连接。"""
    return _open_session(commit=False)
