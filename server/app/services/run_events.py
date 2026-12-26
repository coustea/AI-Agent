"""运行事件传输钩子：进程内有序通道、用户状态队列与 SSE wire payload。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any


def run_status_event(
    *,
    user_id: str,
    conversation_id: str,
    run_id: str,
    turn_id: int,
    status: str,
    action: str,
    created_at: datetime,
    error: str = "",
    error_code: str = "",
) -> dict[str, Any]:
    """构造用户级运行状态事件。"""
    return {
        "type": "run_status",
        "conversation_id": conversation_id,
        "run_id": run_id,
        "turn_id": turn_id,
        "status": status,
        "action": action,
        "created_at": created_at.isoformat(),
        "error": error,
        "error_code": error_code,
    }


def run_status_payload(run: Any) -> dict[str, Any]:
    """从运行记录构造用户级状态事件。"""
    return run_status_event(
        user_id=run.user_id,
        conversation_id=run.conversation_id,
        run_id=run.id,
        turn_id=run.turn_id,
        status=run.status,
        action=run.action,
        created_at=run.created_at,
        error=run.error,
        error_code=run.error_code,
    )


def end_payload(run: Any) -> dict[str, Any]:
    """构造运行结束事件 payload。"""
    return {"status": run.status, "error": run.error, "error_code": run.error_code}


@dataclass(frozen=True)
class RunStreamEvent:
    """一条带单调整数序号的进程内运行实时事件。"""

    seq: int
    name: str
    data: dict[str, Any]


class _RunChannel:
    """单次活跃运行的内存事件缓冲；仅在当前进程存活期间保存事件用于重放。"""

    def __init__(self) -> None:
        self._events: list[RunStreamEvent] = []
        self._closed = False
        self._changed = asyncio.Event()

    def publish(self, name: str, data: dict[str, Any]) -> None:
        """追加一条事件并唤醒所有等待中的订阅者。"""
        self._events.append(
            RunStreamEvent(seq=len(self._events) + 1, name=name, data=data)
        )
        self._wake()

    def close(self) -> None:
        """标记运行结束，订阅者排空已有事件后退出。"""
        if self._closed:
            return
        self._closed = True
        self._wake()

    def _wake(self) -> None:
        """替换等待事件并唤醒旧等待者，避免发布与等待之间丢失唤醒。"""
        waiter = self._changed
        self._changed = asyncio.Event()
        waiter.set()

    async def subscribe(self, after: int) -> AsyncGenerator[RunStreamEvent, None]:
        """按序号顺序输出 seq > after 的事件；通道关闭且缓冲耗尽后结束。"""
        index = 0
        while index < len(self._events) and self._events[index].seq <= after:
            index += 1
        while True:
            while index < len(self._events):
                event = self._events[index]
                index += 1
                yield event
                if event.name == "end":
                    return
            if self._closed:
                return
            waiter = self._changed
            await waiter.wait()


class RunEventBus:
    """运行状态与实时事件钩子：唯一持有进程内通道和前端 SSE wire 字段。"""

    def __init__(self) -> None:
        self._runs: dict[str, _RunChannel] = {}
        self._user_queues: dict[str, set[asyncio.Queue[dict[str, Any] | None]]] = {}
        self._closed = False

    def open_run(self, run_id: str) -> None:
        """在任务启动前登记运行通道，保证首批事件可被订阅和重放。"""
        self._runs[run_id] = _RunChannel()

    def channel(self, run_id: str) -> _RunChannel | None:
        """返回活跃运行通道；运行已清理时由调用方读取数据库终态兜底。"""
        return self._runs.get(run_id)

    def publish(self, run_id: str, name: str, data: dict[str, Any]) -> None:
        """向活跃运行通道追加事件；运行已清理时忽略，不阻塞执行路径。"""
        channel = self._runs.get(run_id)
        if channel is not None:
            channel.publish(name, data)

    def close_run(self, run_id: str) -> None:
        """关闭并移除运行通道；已持有通道的订阅者仍可排空已有事件。"""
        channel = self._runs.pop(run_id, None)
        if channel is not None:
            channel.close()

    def broadcast_status(self, user_id: str, payload: dict[str, Any]) -> None:
        """将运行状态非阻塞分发给该用户的所有状态订阅队列。"""
        for queue in tuple(self._user_queues.get(user_id, ())):
            queue.put_nowait(payload)

    def status_event(
        self,
        user_id: str,
        *,
        conversation_id: str,
        run_id: str,
        turn_id: int,
        status: str,
        action: str,
        created_at: datetime,
        error: str = "",
        error_code: str = "",
    ) -> None:
        """广播一条运行状态变更。"""
        self.broadcast_status(user_id, run_status_event(
            user_id=user_id,
            conversation_id=conversation_id,
            run_id=run_id,
            turn_id=turn_id,
            status=status,
            action=action,
            created_at=created_at,
            error=error,
            error_code=error_code,
        ))

    def status(self, run: Any) -> None:
        """广播运行对象当前状态。"""
        self.broadcast_status(run.user_id, run_status_payload(run))

    def end(self, run: Any) -> None:
        """发布唯一结束帧与终态状态并关闭运行通道。"""
        self.publish(run.id, "end", end_payload(run))
        self.status(run)
        self.close_run(run.id)

    def snapshot(self, runs: list[Any]) -> dict[str, Any]:
        """构造用户级活动运行快照事件。"""
        return {"type": "snapshot", "runs": [run_status_payload(run) for run in runs]}

    async def subscribe_user(
        self,
        user_id: str,
        *,
        load_snapshot: Callable[[], Awaitable[dict[str, Any]]],
    ) -> AsyncGenerator[dict[str, Any], None]:
        """先注册队列再读取活动快照，随后持续输出状态变更直到服务关闭。"""
        if self._closed:
            return
        queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        queues = self._user_queues.setdefault(user_id, set())
        queues.add(queue)
        try:
            yield await load_snapshot()
            while True:
                event = await queue.get()
                if event is None:
                    return
                yield event
        finally:
            queues.discard(queue)
            if not queues:
                self._user_queues.pop(user_id, None)

    def close(self) -> None:
        """停止接收订阅、关闭全部运行通道并唤醒用户状态等待者。"""
        self._closed = True
        for channel in list(self._runs.values()):
            channel.close()
        self._runs.clear()
        for queues in tuple(self._user_queues.values()):
            for queue in queues:
                queue.put_nowait(None)
