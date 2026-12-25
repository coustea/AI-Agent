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

from app.agent.llm import ModelGateError
from app.core.config import settings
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
async def test_resolve_user_api_key_uses_gateway_root_path_and_user_jwt(
    test_engine: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """默认 Key 获取必须访问网关根路径 /api-keys/default，并携带该用户的用户 JWT。"""
    captured: dict[str, Any] = {}

    class _Handler(BaseHTTPRequestHandler):
        """返回网关管理接口信封，并记录请求路径与鉴权头。"""

        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:  # noqa: N802
            captured["path"] = self.path
            captured["authorization"] = self.headers.get("Authorization", "")
            captured["content_length"] = int(self.headers.get("Content-Length") or 0)
            body = json.dumps({
                "code": 0,
                "message": "ok",
                "data": {"api_key": "mg_gateway_default_key"},
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        gateway = replace(
            settings.model_gate,
            base_url=f"http://127.0.0.1:{server.server_port}/v1",
        )
        monkeypatch.setattr(account_service, "settings", replace(settings, model_gate=gateway))
        async with session_scope() as session:
            user = User(email="resolve@example.com", username="Resolve", password_hash="x")
            session.add(user)
            await session.flush()
            user_id = user.id
        resolved = await account_service.resolve_user_api_key(user_id)
    finally:
        server.shutdown()
        thread.join(timeout=2)
        server.server_close()
    assert resolved == "mg_gateway_default_key"
    assert captured["path"] == "/api-keys/default"
    assert captured["authorization"].startswith("Bearer ")
    assert decode_token(captured["authorization"][7:]).user_id == user_id
    assert captured["content_length"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "raw_body"),
    [
        (503, '{"code":503,"message":"unavailable","data":null}'),
        (200, '{"code":0,"data":{}}'),
        (200, '{"code":0,"data":null}'),
        (200, "not-json"),
        (200, '{"api_key":"mg_gateway_default_key"}'),
    ],
)
async def test_resolve_user_api_key_rejects_invalid_gateway_response(
    test_engine: Any,
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    raw_body: str,
) -> None:
    """网关错误状态或缺失 Key 响应统一映射为脱敏的 ModelGateError。"""
    class _Handler(BaseHTTPRequestHandler):
        """返回指定异常响应，验证调用方不信任错误响应正文。"""

        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:  # noqa: N802
            body = raw_body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        gateway = replace(
            settings.model_gate,
            base_url=f"http://127.0.0.1:{server.server_port}/v1",
        )
        monkeypatch.setattr(account_service, "settings", replace(settings, model_gate=gateway))
        async with session_scope() as session:
            user = User(email="badresp@example.com", username="BadResp", password_hash="x")
            session.add(user)
            await session.flush()
            user_id = user.id
        with pytest.raises(ModelGateError):
            await account_service.resolve_user_api_key(user_id)
    finally:
        server.shutdown()
        thread.join(timeout=2)
        server.server_close()


@pytest.mark.asyncio
async def test_resolve_user_api_key_rejects_inactive_user_without_gateway(
    test_engine: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """停用账号在请求管理接口前即被拒绝。"""
    async with session_scope() as session:
        user = User(
            email="disabled@example.com", username="Disabled", password_hash="x", status=0,
        )
        session.add(user)
        await session.flush()
        user_id = user.id

    class _FailClient:
        async def post(self, *args: Any, **kwargs: Any) -> Any:
            """若被调用说明停用用户仍访问了网关。"""
            raise AssertionError("停用用户不应请求网关默认 Key")

    monkeypatch.setattr(account_service, "gateway_http_client", lambda: _FailClient())
    with pytest.raises(ModelGateError, match="不存在或已停用"):
        await account_service.resolve_user_api_key(user_id)


@pytest.mark.asyncio
async def test_register_returns_default_key_and_tolerates_gateway_outage(
    test_engine: Any, temp_roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """注册成功时可一次性返回默认 Key；网关不可用不阻断账号创建与后续登录。"""
    async def resolved(_user_id: str) -> str:
        """模拟网关返回默认 Key。"""
        return "mg_register_key"

    monkeypatch.setattr(account_service, "resolve_user_api_key", resolved)
    async with make_test_client(
        agent=_DisabledAgent(), workspace_root=temp_roots[0], memory_root=temp_roots[1],
    ) as client:
        issued = await client.post(
            "/api/v1/auth/register",
            json={"username": "Reg", "email": "reg@example.com", "password": "password123"},
        )
        assert issued.status_code == 200
        assert issued.json()["data"]["default_api_key"] == "mg_register_key"

        async def unavailable(_user_id: str) -> str:
            """模拟网关暂不可用。"""
            raise ModelGateError("gateway down")

        monkeypatch.setattr(account_service, "resolve_user_api_key", unavailable)
        tolerated = await client.post(
            "/api/v1/auth/register",
            json={"username": "Reg2", "email": "reg2@example.com", "password": "password123"},
        )
        assert tolerated.status_code == 200
        assert tolerated.json()["data"]["default_api_key"] is None
        logged_in = await client.post(
            "/api/v1/auth/login",
            json={"email": "reg2@example.com", "password": "password123"},
        )
        assert logged_in.status_code == 200
