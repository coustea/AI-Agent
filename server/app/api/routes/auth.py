"""认证 HTTP 路由（/api/v1/auth/* 与 /api/v1/profile）。"""

from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from app.api.deps import CurrentUser, DbSession
from app.api.response import fail, ok
from app.schemas.auth import LoginReq, RegisterReq
from app.services import auth as auth_service

router = APIRouter()


@router.post("/auth/register")
async def register_user(req: RegisterReq, session: DbSession) -> JSONResponse:
    """邮箱注册新用户并返回登录凭据。"""
    try:
        resp = await auth_service.register(session, req)
    except ValueError as exc:
        return fail(400, str(exc))
    except auth_service.EmailTakenError as exc:
        return fail(409, str(exc))
    return ok(resp)


@router.post("/auth/login")
async def login_user(req: LoginReq, session: DbSession) -> JSONResponse:
    """邮箱密码登录并返回 JWT Token。"""
    try:
        resp = await auth_service.login(session, req)
    except auth_service.InvalidCredentialsError as exc:
        return fail(401, str(exc))
    except auth_service.UserDisabledError as exc:
        return fail(403, str(exc))
    return ok(resp)


@router.get("/profile")
async def read_profile(identity: CurrentUser, session: DbSession) -> JSONResponse:
    """获取当前登录用户基础信息。"""
    try:
        user = await auth_service.get_profile(session, identity.user_id)
    except auth_service.UserNotFoundError as exc:
        return fail(404, str(exc))
    return ok(user)
