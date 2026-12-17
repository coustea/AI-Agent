"""运行期 Redis 热层事件流、紧凑时间线归约、工作记忆断点与用户级状态广播。"""

from __future__ import annotations

import contextlib
import json
from collections.abc import AsyncGenerator, Callable
from typing import Any

from loguru import logger
from sqlalchemy.orm import defer
from sqlmodel import select

from app.agent.harness.context.messages import dump_messages
from app.agent.runtime.contracts import STATUS_COMPLETED, ContextSnapshot
from app.agent.runtime.stream import apply_message_event
from app.core.async_utils import await_uninterruptible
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
from app.services.usage import fetch_run_usage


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
    peak_concurrency: int = 0,
    tool_calls: list[str] | None = None,
) -> dict[str, Any]:
    """构造统一 done 汇总事件：显式接收网关 RunUsage 与独立并发峰值，失败时不伪造 Usage。"""
    u = usage if isinstance(usage, dict) else None
    return {
        "message_id": message_id,
        "status": status,
        "elapsed_ms": elapsed_ms,
        "thinking_ms": thinking_ms,
        "context_tokens": context_tokens,
        "context_window": context_window,
        "context_breakdown": context_breakdown,
        "input_tokens": u.get("input_tokens") if u is not None else None,
        "output_tokens": u.get("output_tokens") if u is not None else None,
        "total_tokens": u.get("total_tokens") if u is not None else None,
        "cached_tokens": u.get("cached_tokens") if u is not None else None,
        "model_calls": u.get("model_calls") if u is not None else None,
        "pending_calls": u.get("pending_calls") if u is not None else None,
        "unknown_calls": u.get("unknown_calls") if u is not None else None,
        "peak_concurrency": peak_concurrency,
        "tool_calls": tool_calls or None,
        "usage_source": u.get("usage_source") if u is not None else None,
        "usage_complete": bool(u.get("complete", False)) if u is not None else False,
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


def _end_payload(run: AgentRun) -> dict[str, Any]:
    """从已归档的运行构造 SSE 终态。"""
    return {"status": run.status, "message": run.error, "message_id": run.assistant_message_id}


async def finalize_stream(
    run: AgentRun,
    seq: int,
    *,
    event_ttl: int,
    extra_events: list[tuple[str, dict[str, Any]]],
    done_payload: dict[str, Any] | None = None,
) -> None:
    """按已提交的运行记录发布终态，并为热流设置过期时间。"""
    events_key = run_events_key(run.id)
    events = extra_events.copy()
    if done_payload is not None:
        events.append(("done", done_payload))
    events.append(("end", _end_payload(run)))
    try:
        async with get_redis().pipeline(transaction=False) as pipe:
            for cursor, (name, data) in enumerate(events, start=seq + 1):
                pipe.xadd(
                    events_key,
                    {"name": name, "data": json.dumps(data, ensure_ascii=False)},
                    id=f"{cursor}-0",
                )
            pipe.expire(events_key, event_ttl)
            if run.status == STATUS_COMPLETED:
                pipe.delete(run_checkpoint_key(run.conversation_id))
            pipe.publish(
                user_runs_channel(run.user_id),
                json.dumps(run_status_payload(run), ensure_ascii=False),
            )
            await pipe.execute()
    except Exception as exc:
        logger.warning("运行已归档，发布 Redis 终态失败 run_id={}；原因：{}", run.id, error_reason(exc))


async def stream_run_events(
    run: RunResp | AgentRun,
    after: int,
    *,
    context_window: int,
) -> AsyncGenerator[tuple[int, str, dict[str, Any]], None]:
    """按游标订阅运行事件；从头读取且热流已过期时回放归档时间线。"""
    cursor = after
    redis = get_redis()
    events_key = run_events_key(run.id)
    finished = run.finished_at is not None
    while True:
        batches = await redis.xread(
            {events_key: f"{cursor}-0"}, count=100,
            block=None if finished else STREAM_READ_BLOCK_MS,
        )
        for _, entries in batches:
            for entry_id, fields in entries:
                cursor, name, data = parse_stream_entry(entry_id, fields)
                yield cursor, name, data
                if name == "end":
                    return
        if batches:
            continue
        if finished:
            break

        # 阻塞读取超时后核对持久状态；若此时运行已结束，下一轮非阻塞排空尾帧。
        async with readonly_session() as session:
            active_key = (await session.exec(
                select(AgentRun.active_key).where(AgentRun.id == run.id)
            )).one_or_none()
        finished = active_key is None

    # 紧凑时间线与热流分片的游标不对应，仅在尚未消费任何事件时完整回放。
    async with readonly_session() as session:
        statement = (
            select(AgentRun, Conversation.context_tokens, Conversation.context_breakdown)
            .join(Conversation, Conversation.id == AgentRun.conversation_id)
            .where(AgentRun.id == run.id)
        )
        if cursor:
            statement = statement.options(defer(AgentRun.timeline))
        archive = (await session.exec(statement)).first()
    if archive is None:
        return
    current, context_tokens, context_breakdown = archive
    if cursor == 0:
        for entry in current.timeline:
            cursor += 1
            yield cursor, str(entry["name"]), dict(entry["data"])
        if current.assistant_message_id and current.status != "interrupted":
            # 冷回放按 run_id 查询 ModelGate 累计 Usage，不读取本地持久化字段。
            usage = await fetch_run_usage(current.id)
            cursor += 1
            yield cursor, "done", build_done_event(
                message_id=current.assistant_message_id,
                status=current.status,
                elapsed_ms=current.elapsed_ms,
                thinking_ms=current.thinking_ms,
                context_tokens=context_tokens,
                context_window=context_window,
                context_breakdown=context_breakdown,
                usage=usage,
                peak_concurrency=current.peak_concurrency,
            )
    yield cursor, "end", _end_payload(current)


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
        try:
            await pubsub.subscribe(channel)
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
                try:
                    event = json.loads(raw_data)
                except ValueError:
                    logger.warning("忽略无法解析的用户运行态事件 user_id={}", user_id)
                    continue
                if not isinstance(event, dict):
                    continue
                if event.get("type") == "_close":
                    return
                yield event
        finally:
            remaining = self._channel_counts.get(channel, 0) - 1
            if remaining > 0:
                self._channel_counts[channel] = remaining
            else:
                self._channel_counts.pop(channel, None)

            async def _close_pubsub() -> None:
                """关闭当前订阅连接，避免退出或取消后遗留 Redis 连接。"""
                with contextlib.suppress(Exception):
                    await pubsub.unsubscribe(channel)
                with contextlib.suppress(Exception):
                    await pubsub.aclose()

            await await_uninterruptible(_close_pubsub())
