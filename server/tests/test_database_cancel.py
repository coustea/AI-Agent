"""AnyIO 取消域下数据库会话安全清理与连接池健康回归测试。"""

from __future__ import annotations

import asyncio
from typing import Any

import anyio
import pytest
from sqlalchemy import text
from sqlalchemy.exc import InterfaceError

from app.core.database import get_session, readonly_session, session_scope


@pytest.mark.parametrize("mode", ["get_session", "session_scope", "readonly_session"])
async def test_anyio_cancel_scope_cleans_up_session_without_pool_corruption(
    test_engine: Any, mode: str,
) -> None:
    """在 AnyIO 取消域中途取消数据库会话时，不抛出清理期次生错误且连接池后续健康可用。"""
    entered = asyncio.Event()

    async def worker() -> None:
        """进入指定会话原语后执行一次查询并挂起等待外部取消。"""
        if mode == "get_session":
            gen = get_session()
            session = await anext(gen)
            try:
                await session.exec(text("SELECT 1"))
                entered.set()
                await asyncio.sleep(10)
            except BaseException as exc:
                try:
                    await gen.athrow(exc)
                except StopAsyncIteration:
                    pass
                raise
            finally:
                await gen.aclose()
        elif mode == "session_scope":
            async with session_scope() as session:
                await session.exec(text("SELECT 1"))
                entered.set()
                await asyncio.sleep(10)
        else:
            async with readonly_session() as session:
                await session.exec(text("SELECT 1"))
                entered.set()
                await asyncio.sleep(10)

    with anyio.CancelScope() as scope:
        async def cancel_soon() -> None:
            """等待进入会话后立即触发 AnyIO 取消域。"""
            await entered.wait()
            scope.cancel()

        async with anyio.create_task_group() as tg:
            tg.start_soon(worker)
            tg.start_soon(cancel_soon)

    # 取消完成后连接池必须仍可正常执行读写查询。
    async with readonly_session() as session:
        value = (await session.exec(text("SELECT 42"))).scalar_one()
        assert value == 42


async def test_secondary_dbapi_error_during_cancel_cleanup_is_swallowed(
    test_engine: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """模拟取消时 aiomysql 连接已断导致 invalidate/close 抛 InterfaceError，不得放大为非取消异常。"""
    from sqlmodel.ext.asyncio.session import AsyncSession

    async def broken_invalidate(self: AsyncSession) -> None:
        """模拟受损连接销毁阶段抛出驱动异常。"""
        raise InterfaceError("SELECT 1", {}, RuntimeError("Cancelled during execution"))

    monkeypatch.setattr(AsyncSession, "invalidate", broken_invalidate)

    with pytest.raises(asyncio.CancelledError):
        async with readonly_session() as session:
            await session.exec(text("SELECT 1"))
            raise asyncio.CancelledError()

    async with readonly_session() as session:
        assert (await session.exec(text("SELECT 1"))).scalar_one() == 1
