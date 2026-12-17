"""通用异步工具：在取消传播下等待关键清理与提交动作完成。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable


async def await_uninterruptible[T](awaitable: Awaitable[T]) -> T:
    """屏蔽嵌套取消直至清理或写入完成，若期间收到取消则在收尾后补抛。"""
    cancelled = False
    task = asyncio.ensure_future(awaitable)
    # 循环 shield 而不是一次性 await：期间每次取消都先记录，等收尾协程真正结束后再补抛，
    # 保证进程组回收、原子落盘、事务回滚与状态提交不会被外层取消打断。
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    if cancelled:
        raise asyncio.CancelledError
    return task.result()
