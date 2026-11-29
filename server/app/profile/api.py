"""学习者画像与记忆管理 HTTP 路由（/api/v1/learner-profile）。"""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlmodel.ext.asyncio.session import AsyncSession

from app.auth.security import get_current_user
from app.db import get_session
from app.profile import service as profile_service
from app.profile.schemas import LearnerProfileUpdateReq
from app.response import ok

router = APIRouter()


def get_memory_root(request: Request) -> Path:
    """从应用状态获取当前学习记忆根目录。"""
    return request.app.state.memory_root


@router.get("/learner-profile")
async def read_learner_profile(
    session: AsyncSession = Depends(get_session),
    memory_root: Path = Depends(get_memory_root),
) -> JSONResponse:
    """获取当前用户的学习画像与 Agent 长期记忆。"""
    identity = get_current_user()
    resp = await profile_service.get_learner_profile(session, identity.user_id, memory_root)
    return ok(resp)


@router.put("/learner-profile")
async def save_learner_profile(
    req: LearnerProfileUpdateReq,
    session: AsyncSession = Depends(get_session),
    memory_root: Path = Depends(get_memory_root),
) -> JSONResponse:
    """更新学习画像并同步至 DeepAgents /memory/AGENTS.md。"""
    identity = get_current_user()
    resp = await profile_service.update_learner_profile(session, identity.user_id, req, memory_root)
    return ok(resp)
