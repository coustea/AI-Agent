"""统一 HTTP 响应信封与 SSE 传输编码工具（对齐前端协议）。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator, AsyncIterator
from typing import Any

from anyio import CancelScope
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

SSE_HEADERS: dict[str, str] = {
    "Content-Type": "text/event-stream; charset=utf-8",
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}

HEARTBEAT_FRAME = ": ping\n\n"


def ok(data: Any = None, message: str = "ok", status_code: int = 200) -> JSONResponse:
    """构造成功 JSON 响应（业务码 code=0）。"""
    payload: dict[str, Any] = {"code": 0, "message": message}
    if data is not None:
        payload["data"] = jsonable_encoder(data)
    return JSONResponse(status_code=status_code, content=payload)


def fail(status_code: int, message: str) -> JSONResponse:
    """构造错误 JSON 响应（业务码统一为 `status_code * 100`）。"""
    return JSONResponse(
        status_code=status_code, content={"code": status_code * 100, "message": message}
    )


def encode_sse(event: str, data: dict[str, Any]) -> str:
    """将事件名与字典载荷编码为标准 SSE 帧文本。"""
    body = json.dumps(jsonable_encoder(data), ensure_ascii=False, separators=(",", ":"))
    return f"event: {event}\ndata: {body}\n\n"


_STREAM_END = object()


async def sse_with_heartbeat(
    source: AsyncIterator[tuple[str, dict[str, Any]]],
    *,
    heartbeat_seconds: float = 15.0,
) -> AsyncGenerator[str, None]:
    """将领域事件异步流包装为带空闲心跳的 SSE 文本流，单任务消费以保持 ContextVar 与取消作用域一致。"""
    queue: asyncio.Queue[tuple[str, dict[str, Any]] | BaseException | object] = asyncio.Queue(
        maxsize=32
    )

    async def _pump() -> None:
        """在单一协程任务内持续拉取源事件并推入队列。"""
        try:
            async for item in source:
                await queue.put(item)
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            await queue.put(exc)
        else:
            await queue.put(_STREAM_END)
        finally:
            close = getattr(source, "aclose", None)
            if close is not None:
                await close()

    producer = asyncio.create_task(_pump())
    try:
        while True:
            try:
                item = await asyncio.wait_for(queue.get(), timeout=heartbeat_seconds)
            except TimeoutError:
                yield HEARTBEAT_FRAME
                continue
            if item is _STREAM_END:
                return
            if isinstance(item, BaseException):
                raise item
            assert isinstance(item, tuple)
            event_name, data = item
            yield encode_sse(event_name, data)
    finally:
        # ASGI 使用 AnyIO 的持续取消；清理作用域必须屏蔽后续取消，防止保存尚未结束就释放请求依赖。
        with CancelScope(shield=True):
            if not producer.done():
                producer.cancel()
            await asyncio.gather(producer, return_exceptions=True)
