"""账号资料与学习者画像 HTTP 路由（/api/v1/profile 与 /api/v1/learner-profile）。"""

from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from app.api.deps import CurrentUser, DbSession
from app.api.response import ok
from app.services import account as account_service
from app.services import learner_profile as learner_profile_service

router = APIRouter()


@router.get("/profile")
async def read_profile(identity: CurrentUser, session: DbSession) -> JSONResponse:
    """获取当前登录用户基础信息。"""
    return ok(await account_service.get_profile(session, identity.user_id))


@router.get("/learner-profile")
async def read_learner_profile(
    identity: CurrentUser,
    session: DbSession,
) -> JSONResponse:
    """读取从聊天自动生成的只读学习画像；尚未生成时返回 null。"""
    profile = await learner_profile_service.get_learner_profile(session, identity.user_id)
    return ok({"profile": profile})
