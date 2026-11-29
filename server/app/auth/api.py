"""认证 HTTP 路由（/api/v1/auth/* 与 /api/v1/profile）。"""

from __future__ import annotations

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from sqlmodel.ext.asyncio.session import AsyncSession

from app.auth import service as auth_service
from app.auth.schemas import LoginReq, RegisterReq
from app.auth.security import get_current_user
from app.db import get_session
from app.response import fail, ok

router = APIRouter()


@router.post("/auth/register")
async def register_user(
    req: RegisterReq,
    session: AsyncSession = Depends(get_session),
) -> JSONResponse:
    """邮箱注册新用户并返回登录凭据。"""
    try:
        resp = await auth_service.register(session, req)
    except ValueError as exc:
        return fail(400, str(exc))
    except auth_service.EmailTakenError as exc:
        return fail(409, str(exc))
    return ok(resp)


@router.post("/auth/login")
async def login_user(
    req: LoginReq,
    session: AsyncSession = Depends(get_session),
) -> JSONResponse:
    """邮箱密码登录并返回 JWT Token。"""
    try:
        resp = await auth_service.login(session, req)
    except auth_service.InvalidCredentialsError as exc:
        return fail(401, str(exc))
    except auth_service.UserDisabledError as exc:
        return fail(403, str(exc))
    return ok(resp)


@router.get("/profile")
async def read_profile(session: AsyncSession = Depends(get_session)) -> JSONResponse:
    """获取当前登录用户基础信息。"""
    identity = get_current_user()
    try:
        user = await auth_service.get_profile(session, identity.user_id)
    except auth_service.UserNotFoundError as exc:
        return fail(404, str(exc))
    return ok(user)
