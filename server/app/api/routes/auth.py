"""认证 HTTP 路由（仅负责 /api/v1/auth/*）。"""

from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from app.api.deps import DbSession
from app.api.response import ok
from app.schemas.auth import LoginReq, RegisterReq
from app.services import auth as auth_service

router = APIRouter()


@router.post("/auth/register")
async def register_user(req: RegisterReq, session: DbSession) -> JSONResponse:
    """邮箱注册新用户并返回登录凭据。"""
    return ok(await auth_service.register(session, req))


@router.post("/auth/login")
async def login_user(req: LoginReq, session: DbSession) -> JSONResponse:
    """邮箱密码登录并返回 JWT Token。"""
    return ok(await auth_service.login(session, req))
