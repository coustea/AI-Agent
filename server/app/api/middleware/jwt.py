"""JWT 请求认证、请求关联与完整 ASGI 响应生命周期日志。"""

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


class JWTAuthMiddleware:
    """在现有认证边界统一记录 HTTP 终态，覆盖流式响应与异常传播。"""

    def __init__(self, app: ASGIApp) -> None:
        """保存下游 ASGI 应用。"""
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """校验身份并在完整响应结束后记录一次结果，不把已发出的状态改记为 500。"""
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
        headers_ms = None
        reason = ""
        error_id = ""
        cancelled = False
        identity = None

        async def observed_send(message: Message) -> None:
            """观测实际发送的响应头和结束帧，只提取标准错误信封中的安全说明。"""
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
            ctx_token = current_user_ctx.set(None)
            try:
                public = (
                    request.method == "OPTIONS" or request.url.path in _PUBLIC_PATHS
                    or not request.url.path.startswith("/api/v1/")
                )
                auth_error = None
                if not public:
                    header = request.headers.get("Authorization", "")
                    token = header[7:].strip() if header.startswith("Bearer ") else ""
                    if not token:
                        auth_error = AuthError("未登录或缺少认证凭据")
                    else:
                        try:
                            identity = decode_token(token)
                        except AuthError as exc:
                            auth_error = exc
                if auth_error is not None:
                    await fail(401, str(auth_error))(scope, receive, observed_send)
                else:
                    request.state.user_id = identity.user_id if identity else ""
                    current_user_ctx.set(identity)
                    with logger.contextualize(user_id=request.state.user_id):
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
                # 交由 ASGI 服务器关闭残缺响应；已记录的异常不会再次打印堆栈。
                raise
            finally:
                current_user_ctx.reset(ctx_token)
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
