"""学习者画像与记忆管理 HTTP 路由（/api/v1/learner-profile）。"""

from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from app.api.deps import CurrentUser, DbSession, RunServiceDep
from app.api.response import ok
from app.schemas.profile import LearnerProfileUpdateReq
from app.services import profile as profile_service

router = APIRouter()


@router.get("/learner-profile")
async def read_learner_profile(
    identity: CurrentUser,
    session: DbSession,
    runs: RunServiceDep,
) -> JSONResponse:
    """获取当前用户的学习画像与 Agent 长期记忆。"""
    resp = await profile_service.get_learner_profile(session, identity.user_id, runs.cfg.memory_dir)
    return ok(resp)


@router.put("/learner-profile")
async def save_learner_profile(
    req: LearnerProfileUpdateReq,
    identity: CurrentUser,
    session: DbSession,
    runs: RunServiceDep,
) -> JSONResponse:
    """更新学习画像并同步至 DeepAgents /memory/AGENTS.md。"""
    resp = await profile_service.update_learner_profile(
        session, identity.user_id, req, runs.cfg.memory_dir,
    )
    return ok(resp)
