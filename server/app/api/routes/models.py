"""模型目录与当前模型切换 HTTP 路由：只把 ModelGate 结果放入统一响应信封。"""

from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from app.api.deps import CurrentUser
from app.api.response import ok
from app.schemas.models import SelectModelReq
from app.services import models as model_service

router = APIRouter()


@router.get("/models")
async def list_models(identity: CurrentUser) -> JSONResponse:
    """返回 ModelGate 已处理好的回答模型目录与当前模型。"""
    return ok(await model_service.list_models(identity.user_id))


@router.post("/models/select")
async def select_model(payload: SelectModelReq, identity: CurrentUser) -> JSONResponse:
    """由 ModelGate 校验并保存当前用户模型；切换不影响已经开始的运行。"""
    return ok(await model_service.select_model(identity.user_id, payload.model))
