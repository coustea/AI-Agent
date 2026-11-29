"""JWT 请求认证与协程身份上下文。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from fastapi import Request
from fastapi.responses import Response
from loguru import logger
from starlette.middleware.base import BaseHTTPMiddleware

from app.auth.security import AuthError, current_user_ctx, decode_token
from app.logger import error_reason
from app.response import fail

_PUBLIC_PATHS = frozenset({"/healthz", "/readyz", "/api/v1/auth/register", "/api/v1/auth/login"})


class JWTAuthMiddleware(BaseHTTPMiddleware):
    """校验受保护 API 的 JWT 并隔离每个请求的用户身份。"""

    async def dispatch(
        self,
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        """校验 Bearer Token，并在请求结束后恢复身份上下文。

        Args:
            request: 当前 HTTP 请求。
            call_next: 后续请求处理函数。

        Returns:
            后续处理响应，或认证失败响应。
        """
        if (
            request.method == "OPTIONS"
            or request.url.path in _PUBLIC_PATHS
            or not request.url.path.startswith("/api/v1/")
        ):
            return await call_next(request)

        auth_header = request.headers.get("Authorization", "")
        token = auth_header[7:].strip() if auth_header.startswith("Bearer ") else ""
        if not token:
            return fail(401, "未登录或缺少认证凭据")

        try:
            identity = decode_token(token)
        except AuthError as exc:
            logger.debug("JWT 鉴权失败 path={} reason={}", request.url.path, error_reason(exc))
            return fail(401, str(exc))

        ctx_token = current_user_ctx.set(identity)
        try:
            return await call_next(request)
        finally:
            current_user_ctx.reset(ctx_token)
