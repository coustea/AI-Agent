"""轻量进程内滑动窗口 HTTP 限流中间件，防护认证接口与高频请求。"""

from __future__ import annotations

import math
import time
from collections import deque

from fastapi import Request
from starlette.types import ASGIApp, Receive, Scope, Send

from app.api.response import fail
from app.core.config import SecuritySettings
from app.core.security import current_user_ctx

_WINDOW_SECONDS = 60.0
_MAX_BUCKETS = 4096


def _client_ip(request: Request) -> str:
    """提取客户端来源 IP；部署在 Nginx 等反向代理后时优先取 X-Forwarded-For 首个地址。"""
    forwarded = request.headers.get("X-Forwarded-For", "").strip()
    if forwarded:
        return forwarded.split(",", 1)[0].strip()
    if request.client is not None and request.client.host:
        return request.client.host
    return "unknown"


class RateLimitMiddleware:
    """按认证接口（IP）与业务接口（用户或 IP）实施每分钟滑动窗口限流。"""

    def __init__(self, app: ASGIApp, *, security: SecuritySettings) -> None:
        """保存下游应用与每分钟限流阈值配置。"""
        self.app = app
        self.security = security
        # 依赖 Python dict 插入顺序作为轻量近似 LRU，配合上限淘汰防止伪造 IP 耗尽内存。
        self._buckets: dict[str, deque[float]] = {}

    def _consume(self, key: str, limit: int, now: float) -> int | None:
        """登记本次请求时间；超限时返回建议重试等待秒数，未超限返回 None。"""
        cutoff = now - _WINDOW_SECONDS
        bucket = self._buckets.get(key)
        if bucket is None:
            if len(self._buckets) >= _MAX_BUCKETS:
                stale = [k for k, q in self._buckets.items() if not q or q[-1] <= cutoff]
                for k in stale:
                    self._buckets.pop(k, None)
                # 若全量桶均处于活跃窗口内（例如伪造 IP 泛洪），弹出最早插入键守住内存硬上限。
                while len(self._buckets) >= _MAX_BUCKETS:
                    self._buckets.pop(next(iter(self._buckets)), None)
            bucket = deque()
            self._buckets[key] = bucket
        # 剔除滑出 60 秒窗口的旧请求时间戳，仅保留当前有效窗口计数。
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if len(bucket) >= limit:
            # 按窗口内最早一条记录距离过期的剩余时间计算 Retry-After（至少 1 秒）。
            retry_after = max(1, math.ceil(_WINDOW_SECONDS - (now - bucket[0])))
            return retry_after
        bucket.append(now)
        return None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """仅对 /api/v1/ 业务和认证请求计数，超限时返回标准 429 错误信封。"""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        path = request.url.path
        # 放行 CORS 预检与 /healthz、/readyz 等非业务探针路径。
        if request.method == "OPTIONS" or not path.startswith("/api/v1/"):
            await self.app(scope, receive, send)
            return

        now = time.monotonic()
        # 认证接口按来源 IP 严控防爆破；业务接口优先按已认证用户 ID 隔离，未登录回退 IP。
        if path.startswith("/api/v1/auth/"):
            key = f"auth:{_client_ip(request)}"
            limit = self.security.auth_rate_limit_rpm
        else:
            identity = current_user_ctx.get()
            subject = identity.user_id if identity is not None else _client_ip(request)
            key = f"api:{subject}"
            limit = self.security.rate_limit_rpm

        retry_after = self._consume(key, limit, now)
        if retry_after is not None:
            response = fail(429, "请求过于频繁，请稍后重试")
            response.headers["Retry-After"] = str(retry_after)
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)
