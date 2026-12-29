"""模型目录与当前模型切换 HTTP 路由：由 server/models.json 注册表驱动。"""

from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from app.api.deps import CurrentUser, DbSession
from app.api.response import ok
from app.schemas.models import SelectModelReq
from app.services import models as model_service

router = APIRouter()


@router.get("/models")
async def list_models(identity: CurrentUser) -> JSONResponse:
    """返回标准模型目录与当前用户的显式选择。"""
    return ok(await model_service.list_models(identity.user_id))


@router.post("/models/select")
async def select_model(
    payload: SelectModelReq,
    identity: CurrentUser,
    session: DbSession,
) -> JSONResponse:
    """校验并切换当前用户的活动模型；切换不影响已经开始的运行。"""
    return ok(await model_service.select_model(session, identity.user_id, payload.model))
