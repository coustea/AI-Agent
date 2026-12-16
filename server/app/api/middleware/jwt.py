"""HTTP 请求上下文观测中间件与纯 JWT 认证中间件。"""

from __future__ import annotations

import asyncio
import json
import time
from uuid import uuid4

from fastapi import Request
from loguru import logger
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.api.response import fail
from app.core.logger import error_reason, log_exception
from app.core.security import AuthError, current_user_ctx, decode_token

_PUBLIC_PATHS = frozenset({"/healthz", "/readyz", "/api/v1/auth/register", "/api/v1/auth/login"})


class RequestLogMiddleware:
    """为每个 HTTP 请求注入 X-Request-ID、记录终态访问日志并兜底未捕获 500。"""

    def __init__(self, app: ASGIApp) -> None:
        """保存下游 ASGI 应用。"""
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """追踪完整响应生命周期（含流式 SSE 与取消），不覆写已发出状态码。"""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        request.state.request_id = uuid4().hex
        request.state.user_id = ""
        request.state.validation_fields = []
        started = time.monotonic()
        status = 0
        response_complete = False
        headers_ms: int | None = None
        reason = ""
        error_id = ""
        cancelled = False

        async def observed_send(message: Message) -> None:
            """注入请求 ID 并记录最终状态码与错误信封说明。"""
            nonlocal status, response_complete, headers_ms, reason
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["X-Request-ID"] = request.state.request_id
                status = message["status"]
                headers_ms = int((time.monotonic() - started) * 1000)
                await send(message)
                return
            if message["type"] == "http.response.body":
                body = message.get("body", b"")
                if status >= 400 and not message.get("more_body", False) and len(body) <= 8192:
                    try:
                        payload = json.loads(body)
                    except ValueError:
                        pass
                    else:
                        if isinstance(payload, dict) and isinstance(payload.get("message"), str):
                            reason = payload["message"]
                await send(message)
                if not message.get("more_body", False):
                    response_complete = True
                return
            await send(message)

        with logger.contextualize(
            request_id=request.state.request_id, http_method=request.method, http_path=request.url.path,
        ):
            try:
                await self.app(scope, receive, observed_send)
            except asyncio.CancelledError:
                cancelled = True
                raise
            except Exception as exc:
                error_id = log_exception(
                    exc, "HTTP 处理失败 status={} response_complete={}；原因：{}",
                    status or "not_sent", response_complete, error_reason(exc),
                    user_id=request.state.user_id,
                )
                if not status:
                    await fail(500, "服务内部错误，请稍后重试")(scope, receive, observed_send)
                raise
            finally:
                level = "ERROR" if error_id else "WARNING" if status >= 400 or cancelled else "INFO"
                if request.url.path in {"/healthz", "/readyz"} and status < 400 and not error_id:
                    level = "DEBUG"
                logger.bind(user_id=request.state.user_id, error_id=error_id).log(
                    level,
                    "HTTP 结束 status={} response_complete={} cancelled={} headers_ms={} elapsed_ms={} reason={} fields={}",
                    status or "not_sent", response_complete, cancelled, headers_ms,
                    int((time.monotonic() - started) * 1000), reason or "-",
                    request.state.validation_fields,
                )


class JWTAuthMiddleware:
    """纯 JWT Bearer 鉴权中间件：校验凭据并绑定当前请求身份上下文。"""

    def __init__(self, app: ASGIApp) -> None:
        """保存下游 ASGI 应用。"""
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """放行公开路径，对受保护 /api/v1/* 请求解码 JWT 并写入 current_user_ctx。"""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        public = (
            request.method == "OPTIONS"
            or request.url.path in _PUBLIC_PATHS
            or not request.url.path.startswith("/api/v1/")
        )
        ctx_token = current_user_ctx.set(None)
        try:
            identity = None
            if not public:
                header = request.headers.get("Authorization", "")
                token = header[7:].strip() if header.startswith("Bearer ") else ""
                if not token:
                    await fail(401, "未登录或缺少认证凭据")(scope, receive, send)
                    return
                try:
                    identity = decode_token(token)
                except AuthError as exc:
                    await fail(401, str(exc))(scope, receive, send)
                    return
            request.state.user_id = identity.user_id if identity else ""
            current_user_ctx.set(identity)
            with logger.contextualize(user_id=request.state.user_id):
                await self.app(scope, receive, send)
        finally:
            current_user_ctx.reset(ctx_token)
