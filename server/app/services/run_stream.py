"""运行期 Redis 热层事件流、紧凑时间线归约、工作记忆断点与用户级状态广播。"""

from __future__ import annotations

import contextlib
import json
from collections.abc import AsyncGenerator, Callable
from typing import Any

import anyio
from loguru import logger

from app.agent.harness.context.messages import dump_messages
from app.agent.runtime.contracts import ContextSnapshot
from app.agent.runtime.stream import apply_message_event
from app.core.database import readonly_session
from app.core.logger import error_reason
from app.core.redis import (
    STREAM_READ_BLOCK_MS,
    get_redis,
    run_checkpoint_key,
    run_events_key,
    user_runs_channel,
)
from app.models import AgentRun, Conversation
from app.repositories import chat as repo
from app.schemas.chat import RunResp


def append_timeline(
    timeline: list[dict[str, Any]],
    name: str,
    data: dict[str, Any],
) -> None:
    """将实时事件归约为紧凑的历史时间线（合并同调用正文分片，每个工具仅留一条最终态）。"""
    if name == "message":
        call_id = data.get("call_id")
        text = str(data.get("text") or "")
        if data.get("reset"):
            timeline[:] = [
                entry for entry in timeline
                if not (entry["name"] == "message" and entry["data"].get("call_id") == call_id)
            ]
            if text:
                timeline.append({"name": "message", "data": {"text": text, "call_id": call_id}})
            return
        if not text:
            return
        if (
            timeline
            and timeline[-1]["name"] == "message"
            and timeline[-1]["data"].get("call_id") == call_id
        ):
            timeline[-1]["data"]["text"] = str(timeline[-1]["data"].get("text") or "") + text
        else:
            timeline.append({"name": "message", "data": {"text": text, "call_id": call_id}})
        return

    if name == "progress" and data.get("phase") in {"tool", "summary"}:
        key = (data.get("call_id"), data.get("agent"), data.get("parent_call_id"))
        for entry in timeline:
            if entry["name"] != "progress":
                continue
            existing = entry["data"]
            if (existing.get("call_id"), existing.get("agent"), existing.get("parent_call_id")) == key:
                if data.get("phase") == "summary":
                    entry["data"] = {**existing, **data}
                    return
                merged = {
                    **existing,
                    "state": data.get("state", existing.get("state")),
                    "elapsed_ms": data.get("elapsed_ms", existing.get("elapsed_ms")),
                }
                if "result" in data:
                    merged["result"] = data["result"]
                if data.get("sources"):
                    merged["sources"] = data["sources"]
                if "detail" in data:
                    merged["detail"] = data["detail"]
                entry["data"] = merged
                return
        timeline.append({"name": "progress", "data": dict(data)})


def close_compactions(
    timeline: list[dict[str, Any]], status: str,
) -> list[tuple[str, dict[str, Any]]]:
    """补齐图流关闭时尚未消费的压缩终态，供实时补帧与历史回放共用。"""
    events: list[tuple[str, dict[str, Any]]] = []
    for entry in timeline:
        data = entry["data"]
        if entry["name"] == "progress" and data.get("phase") == "summary" and data["state"] == "running":
            terminal = {**data, "state": "cancelled" if status == "cancelled" else "failed"}
            entry["data"] = terminal
            events.append(("progress", terminal))
    return events


def run_status_payload(run: AgentRun, *, title: str | None = None) -> dict[str, Any]:
    """构造用户级状态流单条运行状态事件载荷。"""
    payload: dict[str, Any] = {
        "type": "run_status",
        "conversation_id": run.conversation_id,
        "run_id": run.id,
        "status": run.status,
        "action": run.action,
        "created_at": run.created_at.isoformat(),
        "error": run.error,
    }
    if title is not None:
        payload["title"] = title
    return payload


def build_done_event(
    *,
    message_id: int,
    status: str,
    elapsed_ms: int,
    thinking_ms: int,
    context_tokens: int,
    context_window: int,
    context_breakdown: dict[str, int] | None,
    usage: dict[str, Any] | None,
    tool_calls: list[str] | None = None,
) -> dict[str, Any]:
    """构造统一的 done 结束汇总事件载荷（供热流直推与冷回放共用）。"""
    u = usage or {}
    return {
        "message_id": message_id,
        "status": status,
        "elapsed_ms": elapsed_ms,
        "thinking_ms": thinking_ms,
        "context_tokens": context_tokens,
        "context_window": context_window,
        "context_breakdown": context_breakdown,
        "input_tokens": u.get("input_tokens"),
        "output_tokens": u.get("output_tokens"),
        "total_tokens": u.get("total_tokens"),
        "cached_tokens": u.get("cached_tokens", 0),
        "model_calls": u.get("model_calls", 0),
        "peak_concurrency": u.get("peak_concurrency", 0),
        "tool_calls": tool_calls or None,
        "usage_complete": bool(u.get("complete", False)),
    }


def parse_stream_entry(entry_id: str, fields: dict[str, str]) -> tuple[int, str, dict[str, Any]]:
    """解析 Redis Stream 条目为递增整数游标、事件名与字典载荷。"""
    cursor = int(entry_id.split("-", 1)[0])
    name = fields.get("name", "")
    raw_data = fields.get("data", "{}")
    data = json.loads(raw_data) if raw_data else {}
    return cursor, name, data


def decode_checkpoint(raw: str | None, user_message_id: int) -> dict[str, Any] | None:
    """反序列化并校验 Redis 工作记忆断点，仅接受归属于当前用户提问的非空消息列表。"""
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if (
        not isinstance(data, dict)
        or data.get("user_message_id") != user_message_id
        or not isinstance(data.get("messages"), list)
        or not data["messages"]
    ):
        return None
    return data


async def push_event(
    run_id: str,
    seq: int,
    name: str,
    data: dict[str, Any],
    timeline: list[dict[str, Any]],
) -> int:
    """向 Redis Stream 直推实时事件，并在内存中归约紧凑历史时间线。"""
    seq += 1
    append_timeline(timeline, name, data)
    fields = {"name": name, "data": json.dumps(data, ensure_ascii=False)}
    await get_redis().xadd(run_events_key(run_id), fields, id=f"{seq}-0")
    return seq


async def save_checkpoint(
    conversation_id: str,
    user_message_id: int,
    snapshot: ContextSnapshot,
    *,
    ttl_seconds: int,
) -> None:
    """将运行中工作记忆断点写入 Redis String，全程不触碰 MySQL。"""
    payload = json.dumps(
        {
            "user_message_id": user_message_id,
            "messages": dump_messages(snapshot.messages),
            "tokens": snapshot.tokens,
            "breakdown": snapshot.breakdown,
        },
        ensure_ascii=False,
    )
    await get_redis().set(run_checkpoint_key(conversation_id), payload, ex=ttl_seconds)


async def load_checkpoint(conversation_id: str, user_message_id: int) -> dict[str, Any] | None:
    """读取并校验会话在 Redis 中的工作记忆断点，读取失败仅告警并允许回退 MySQL。"""
    try:
        raw = await get_redis().get(run_checkpoint_key(conversation_id))
    except Exception as exc:
        logger.warning(
            "读取 Redis 工作记忆断点失败 conv_id={}；原因：{}",
            conversation_id, error_reason(exc),
        )
        return None
    return decode_checkpoint(raw, user_message_id)


async def recover_stream(
    run_id: str,
) -> tuple[int, list[tuple[str | None, str]], list[dict[str, Any]]]:
    """从 Redis Stream 回收兜底收尾所需的最大游标、已输出正文分片与紧凑时间线。"""
    segments: list[tuple[str | None, str]] = []
    timeline: list[dict[str, Any]] = []
    last_seq = 0
    try:
        entries = await get_redis().xrange(run_events_key(run_id))
        for entry_id, fields in entries:
            seq, name, data = parse_stream_entry(entry_id, fields)
            last_seq = max(last_seq, seq)
            if name == "message":
                apply_message_event(segments, data)
            append_timeline(timeline, name, data)
    except Exception as exc:
        logger.warning("读取 Redis 事件流兜底回收失败 run_id={}；原因：{}", run_id, error_reason(exc))
    return last_seq, segments, timeline


async def finalize_stream(
    run_id: str,
    seq: int,
    *,
    status: str,
    error: str,
    message_id: int | None,
    conversation_id: str | None,
    user_id: str | None,
    event_ttl: int,
    done_payload: dict[str, Any] | None = None,
    extra_events: list[tuple[str, dict[str, Any]]] | None = None,
    finished_payload: dict[str, Any] | None = None,
    clear_checkpoint: bool = False,
) -> None:
    """单次 Redis 管道完成终态事件补帧、Stream TTL、断点清理与用户态广播。"""
    events_key = run_events_key(run_id)
    end_payload = {"status": status, "message": error, "message_id": message_id}
    async with get_redis().pipeline(transaction=False) as pipe:
        for name, data in extra_events or []:
            seq += 1
            pipe.xadd(
                events_key,
                {"name": name, "data": json.dumps(data, ensure_ascii=False)},
                id=f"{seq}-0",
            )
        if done_payload is not None:
            seq += 1
            pipe.xadd(
                events_key,
                {"name": "done", "data": json.dumps(done_payload, ensure_ascii=False)},
                id=f"{seq}-0",
            )
        seq += 1
        pipe.xadd(
            events_key,
            {"name": "end", "data": json.dumps(end_payload, ensure_ascii=False)},
            id=f"{seq}-0",
        )
        pipe.expire(events_key, event_ttl)
        if clear_checkpoint and conversation_id:
            pipe.delete(run_checkpoint_key(conversation_id))
        if finished_payload is not None and user_id:
            pipe.publish(
                user_runs_channel(user_id),
                json.dumps(finished_payload, ensure_ascii=False),
            )
        await pipe.execute()


async def stream_run_events(
    run: RunResp | AgentRun,
    after: int,
    *,
    context_window: int,
) -> AsyncGenerator[tuple[int, str, dict[str, Any]], None]:
    """订阅 Redis Stream 实时事件流；24h 后热流过期时自动退化为 MySQL timeline 冷回放。"""
    run_id = run.id
    cursor = after
    redis = get_redis()
    events_key = run_events_key(run_id)

    def _unpack_batch(resp: Any) -> list[tuple[int, str, dict[str, Any]]]:
        """解包 XREAD 批次并推进本地整数游标。"""
        nonlocal cursor
        items: list[tuple[int, str, dict[str, Any]]] = []
        for _, entries in resp:
            for entry_id, fields in entries:
                seq, name, data = parse_stream_entry(entry_id, fields)
                cursor = seq
                items.append((seq, name, data))
                if name == "end":
                    return items
        return items

    async def _drain_available() -> AsyncGenerator[tuple[int, str, dict[str, Any]], None]:
        """非阻塞排空 Redis Stream 中当前游标之后的全部存量事件。"""
        while True:
            resp = await redis.xread({events_key: f"{cursor}-0"}, count=100)
            if not resp:
                return
            for item in _unpack_batch(resp):
                yield item
                if item[1] == "end":
                    return

    # 终态运行先走非阻塞热流排空，热流已过期则从 MySQL timeline 冷回放。
    if run.finished_at is not None:
        saw_end = False
        async for item in _drain_available():
            yield item
            if item[1] == "end":
                saw_end = True
                break
        if saw_end:
            return
        key_exists = bool(await redis.exists(events_key))
        async with readonly_session() as session:
            current_run = await session.get(AgentRun, run_id)
            if current_run is None:
                return
            conv = (
                await session.get(Conversation, current_run.conversation_id)
                if not key_exists and after == 0
                else None
            )
        if not key_exists and after == 0:
            for entry in current_run.timeline or []:
                cursor += 1
                yield cursor, str(entry["name"]), dict(entry["data"])
            if current_run.assistant_message_id and current_run.status != "interrupted":
                cursor += 1
                yield cursor, "done", build_done_event(
                    message_id=current_run.assistant_message_id,
                    status=current_run.status,
                    elapsed_ms=current_run.elapsed_ms,
                    thinking_ms=current_run.thinking_ms,
                    context_tokens=conv.context_tokens if conv is not None else 0,
                    context_window=context_window,
                    context_breakdown=conv.context_breakdown if conv is not None else None,
                    usage=current_run.usage,
                )
        yield cursor, "end", {
            "status": current_run.status,
            "message": current_run.error,
            "message_id": current_run.assistant_message_id,
        }
        return

    # 活跃运行：XREAD BLOCK 零轮询直推，仅在 15s 静默窗口核对 DB 防止孤儿订阅。
    while True:
        resp = await redis.xread(
            {events_key: f"{cursor}-0"},
            count=100,
            block=STREAM_READ_BLOCK_MS,
        )
        if resp:
            for item in _unpack_batch(resp):
                yield item
                if item[1] == "end":
                    return
            continue

        async with readonly_session() as session:
            current_run = await session.get(AgentRun, run_id)
        if current_run is None:
            return
        if current_run.active_key is None:
            saw_end = False
            async for item in _drain_available():
                yield item
                if item[1] == "end":
                    saw_end = True
                    break
            if not saw_end:
                yield cursor, "end", {
                    "status": current_run.status,
                    "message": current_run.error,
                    "message_id": current_run.assistant_message_id,
                }
            return


class UserRunBroadcaster:
    """管理用户级运行状态 Redis Pub/Sub 广播与按频道引用计数的优雅退出。"""

    def __init__(self) -> None:
        """初始化在线频道引用计数表。"""
        self._channel_counts: dict[str, int] = {}

    async def publish(self, user_id: str, payload: dict[str, Any]) -> None:
        """向指定用户频道广播运行态变更，异常仅记告警不中断主流程。"""
        try:
            await get_redis().publish(
                user_runs_channel(user_id),
                json.dumps(payload, ensure_ascii=False),
            )
        except Exception as exc:
            logger.warning("广播用户运行态事件失败 user_id={}；原因：{}", user_id, error_reason(exc))

    async def close_all(self) -> None:
        """服务关闭时向所有在线订阅频道发送内部唤醒帧，促使 SSE 协程立即退出。"""
        if not self._channel_counts:
            return
        close_msg = json.dumps({"type": "_close"})
        redis = get_redis()
        for channel in list(self._channel_counts):
            with contextlib.suppress(Exception):
                await redis.publish(channel, close_msg)

    async def subscribe(
        self,
        user_id: str,
        *,
        is_closing: Callable[[], bool],
    ) -> AsyncGenerator[dict[str, Any], None]:
        """先推送用户当前全部活跃运行快照，再持续转发 Redis Pub/Sub 状态变更。"""
        if is_closing():
            return
        channel = user_runs_channel(user_id)
        pubsub = get_redis().pubsub()
        self._channel_counts[channel] = self._channel_counts.get(channel, 0) + 1
        await pubsub.subscribe(channel)
        try:
            async with readonly_session() as session:
                runs = await repo.list_active_runs(session, user_id)
            yield {
                "type": "snapshot",
                "runs": [run_status_payload(run) for run in runs],
            }
            while not is_closing():
                message = await pubsub.get_message(
                    ignore_subscribe_messages=True, timeout=STREAM_READ_BLOCK_MS / 1000,
                )
                if message is None:
                    continue
                raw_data = message.get("data")
                if not isinstance(raw_data, str):
                    continue
                event = json.loads(raw_data)
                if event.get("type") == "_close":
                    return
                yield event
        finally:
            remaining = self._channel_counts.get(channel, 0) - 1
            if remaining > 0:
                self._channel_counts[channel] = remaining
            else:
                self._channel_counts.pop(channel, None)
            with anyio.CancelScope(shield=True):
                with contextlib.suppress(Exception):
                    await pubsub.unsubscribe(channel)
                    await pubsub.aclose()
