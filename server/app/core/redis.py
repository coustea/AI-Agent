"""极简 Redis 异步客户端生命周期、键名约定与批量清理工具。"""

from __future__ import annotations

import contextlib
from collections.abc import Sequence

from loguru import logger
from redis.asyncio import Redis, from_url

from app.core.config import settings
from app.core.logger import error_reason

# 实时事件流单次阻塞读取窗口；客户端 socket 读超时必须比它更长，
# 否则 XREAD BLOCK 会在客户端被误判为读超时（redis-py 默认仅 5 秒）。
STREAM_READ_BLOCK_MS = 15_000
# 阻塞读窗口 + 调度与网络余量；普通命令最多等待该时长。
REDIS_SOCKET_TIMEOUT_SECONDS = STREAM_READ_BLOCK_MS / 1000 + 5.0
# 本地/内网 Redis 建连超时，避免网络故障时长时间挂起。
REDIS_CONNECT_TIMEOUT_SECONDS = 5.0

_client: Redis | None = None


def _build_client(url: str) -> Redis:
    """按统一超时策略创建 Redis 客户端，让阻塞读窗口始终长于客户端读超时。"""
    return from_url(
        url,
        decode_responses=True,
        socket_timeout=REDIS_SOCKET_TIMEOUT_SECONDS,
        socket_connect_timeout=REDIS_CONNECT_TIMEOUT_SECONDS,
    )


async def init_redis(url: str | None = None) -> Redis:
    """初始化全局 Redis 异步客户端并校验连接可用性。"""
    global _client
    await close_redis()
    client = _build_client(url or settings.redis.url)
    try:
        await client.ping()
    except Exception:
        with contextlib.suppress(Exception):
            await client.aclose()
        raise
    _client = client
    return client


async def close_redis() -> None:
    """关闭并重置全局 Redis 异步客户端。"""
    global _client
    client, _client = _client, None
    if client is not None:
        with contextlib.suppress(Exception):
            await client.aclose()


def get_redis() -> Redis:
    """获取当前进程共享的 Redis 异步客户端（未显式初始化时按配置懒建连接）。"""
    global _client
    if _client is None:
        _client = _build_client(settings.redis.url)
    return _client


async def check_redis_ready() -> None:
    """探活校验 Redis 连接是否就绪。"""
    await get_redis().ping()


def run_events_key(run_id: str) -> str:
    """返回单次运行的实时事件流 Redis Stream 键名。"""
    return f"run:events:{run_id}"


def run_checkpoint_key(conversation_id: str) -> str:
    """返回会话运行中工作记忆断点 Redis String 键名。"""
    return f"run:checkpoint:{conversation_id}"


def user_runs_channel(user_id: str) -> str:
    """返回用户级运行态变更 Redis Pub/Sub 频道名。"""
    return f"user:runs:{user_id}"


async def _delete_keys(keys: list[str], label: str) -> None:
    """批量删除去重后的 Redis 键，异常仅记告警不阻断业务。"""
    if not keys:
        return
    try:
        await get_redis().delete(*keys)
    except Exception as exc:
        logger.warning("批量清理 Redis {}失败 count={}；原因：{}", label, len(keys), error_reason(exc))


async def delete_checkpoints(conversation_ids: Sequence[str]) -> None:
    """批量清理指定会话的 Redis 工作记忆断点，异常仅记告警不阻断业务。"""
    keys = [run_checkpoint_key(cid) for cid in dict.fromkeys(conversation_ids) if cid]
    await _delete_keys(keys, "断点")


async def delete_run_streams(run_ids: Sequence[str]) -> None:
    """批量清理指定运行的 Redis 实时事件流，异常仅记告警不阻断业务。"""
    keys = [run_events_key(rid) for rid in dict.fromkeys(run_ids) if rid]
    await _delete_keys(keys, "事件流")


async def purge_all_run_keys() -> int:
    """扫描并清理当前库下全部运行期 Redis 键（用于开发库重置）。"""
    redis = get_redis()
    removed = 0
    for pattern in ("run:events:*", "run:checkpoint:*"):
        batch: list[str] = []
        async for key in redis.scan_iter(match=pattern, count=200):
            batch.append(key)
            if len(batch) >= 200:
                removed += int(await redis.delete(*batch))
                batch.clear()
        if batch:
            removed += int(await redis.delete(*batch))
    return removed
