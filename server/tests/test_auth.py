"""认证模块单元测试：注册、重复邮箱冲突、登录、JWT 鉴权、资料查询与默认 Key 获取。"""

from __future__ import annotations

import json
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import threading
from typing import Any

from fastapi.responses import Response
from httpx import ASGITransport, AsyncClient
from starlette.types import Receive, Scope, Send
import pytest

from app.config.config import settings
from app.core.database import session_scope
from app.core.security import (
    AuthError,
    AuthIdentity,
    create_token,
    current_user_ctx,
    decode_token,
    get_current_user,
)
from app.api.middleware.jwt import JWTAuthMiddleware
from app.models import User
from app.services import account as account_service
from tests.conftest import make_test_client


class _DisabledAgent:
    """占位禁用 Agent，仅用于测试非对话端点。"""

    enabled: bool = False


@pytest.mark.asyncio
async def test_auth_register_login_and_profile(test_engine: Any, temp_roots: tuple[Path, Path]) -> None:
    """验证注册、重复邮箱拦截、登录与受保护 /api/v1/profile 完整链路。"""
    ws, mem = temp_roots
    async with make_test_client(agent=_DisabledAgent(), workspace_root=ws, memory_root=mem) as client:
        unauth = await client.get("/api/v1/profile")
        assert unauth.status_code == 401
        assert unauth.json()["code"] == 40100

        reg = await client.post(
            "/api/v1/auth/register",
            json={"username": "Alice", "email": "alice@example.com", "password": "password123"},
        )
        assert reg.status_code == 200
        body = reg.json()
        assert body["code"] == 0
        token = body["data"]["token"]
        assert body["data"]["user"]["email"] == "alice@example.com"

        dup = await client.post(
            "/api/v1/auth/register",
            json={"username": "Alice2", "email": "ALICE@example.com", "password": "password123"},
        )
        assert dup.status_code == 409

        bad_login = await client.post(
            "/api/v1/auth/login",
            json={"email": "alice@example.com", "password": "wrong"},
        )
        assert bad_login.status_code == 401

        login = await client.post(
            "/api/v1/auth/login",
            json={"email": "alice@example.com", "password": "password123"},
        )
        assert login.status_code == 200
        assert login.json()["code"] == 0

        prof = await client.get("/api/v1/profile", headers={"Authorization": f"Bearer {token}"})
        assert prof.status_code == 200
        assert prof.json()["data"]["username"] == "Alice"


@pytest.mark.parametrize(
    ("method", "path", "authorization", "expected_status"),
    [
        ("GET", "/healthz", "Bearer invalid", 204),
        ("GET", "/readyz", "", 204),
        ("POST", "/api/v1/auth/register", "", 204),
        ("POST", "/api/v1/auth/login", "", 204),
        ("OPTIONS", "/api/v1/profile", "", 204),
        ("GET", "/docs", "", 204),
        ("GET", "/api/v1/profile", "", 401),
        ("GET", "/api/v1/profile", "Basic invalid", 401),
        ("GET", "/api/v1/profile", "Bearer invalid", 401),
    ],
)
async def test_jwt_middleware_access_rules(
    method: str, path: str, authorization: str, expected_status: int,
) -> None:
    """验证公开路径、预检请求放行，以及受保护路径的认证拦截。"""
    async def downstream(scope: Scope, receive: Receive, send: Send) -> None:
        """返回已到达下游 ASGI 应用的标记响应。"""
        await Response(status_code=204)(scope, receive, send)

    app = JWTAuthMiddleware(downstream)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.request(method, path, headers={"Authorization": authorization})
    assert response.status_code == expected_status


@pytest.mark.parametrize("fail", [False, True])
async def test_jwt_middleware_restores_identity(fail: bool) -> None:
    """验证认证身份向下游传递，并在正常结束或异常时恢复上下文。"""
    user = User(email="alice@example.com", username="Alice", password_hash="unused")
    token = create_token(user)
    previous = AuthIdentity(user_id="outer")
    ctx_token = current_user_ctx.set(previous)

    async def downstream(scope: Scope, receive: Receive, send: Send) -> None:
        """核实下游身份并按测试分支返回或抛出异常。"""
        assert get_current_user().user_id == user.id
        if fail:
            raise AuthError("下游认证失败")
        await Response(status_code=204)(scope, receive, send)

    try:
        async with AsyncClient(transport=ASGITransport(app=JWTAuthMiddleware(downstream)), base_url="http://test") as client:
            if fail:
                with pytest.raises(AuthError, match="下游认证失败"):
                    await client.get("/api/v1/profile", headers={"Authorization": f"Bearer {token}"})
            else:
                response = await client.get("/api/v1/profile", headers={"Authorization": f"Bearer {token}"})
                assert response.status_code == 204
        assert current_user_ctx.get() is previous
    finally:
        current_user_ctx.reset(ctx_token)


@pytest.mark.asyncio
async def test_register_and_login_do_not_depend_on_llm_config(
    test_engine: Any, temp_roots: tuple[Path, Path],
) -> None:
    """Mentorly 账号注册与登录完全独立，不依赖外部模型配置，也不返回 default_api_key。"""
    async with make_test_client(
        agent=_DisabledAgent(), workspace_root=temp_roots[0], memory_root=temp_roots[1],
    ) as client:
        registered = await client.post(
            "/api/v1/auth/register",
            json={"username": "Reg", "email": "reg@example.com", "password": "password123"},
        )
        assert registered.status_code == 200
        data = registered.json()["data"]
        assert data["token"]
        assert "default_api_key" not in data

        logged_in = await client.post(
            "/api/v1/auth/login",
            json={"email": "reg@example.com", "password": "password123"},
        )
        assert logged_in.status_code == 200
        assert logged_in.json()["data"]["token"]
