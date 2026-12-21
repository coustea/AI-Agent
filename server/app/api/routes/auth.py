"""认证 HTTP 路由（仅负责 /api/v1/auth/*）。"""

from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from app.api.deps import DbSession
from app.api.response import ok
from app.schemas.auth import LoginReq, RegisterReq
from app.services import account as account_service

router = APIRouter()


@router.post("/auth/register")
async def register_user(
    req: RegisterReq,
    session: DbSession,
) -> JSONResponse:
    """邮箱注册新用户并返回登录凭据与一次性默认 API Key。"""
    return ok(
        await account_service.register(session, req),
        headers={"Cache-Control": "no-store"},
    )


@router.post("/auth/login")
async def login_user(req: LoginReq, session: DbSession) -> JSONResponse:
    """邮箱密码登录并返回 JWT Token。"""
    return ok(await account_service.login(session, req))
