"""模型目录与当前模型切换 HTTP 路由。"""

from __future__ import annotations

from dataclasses import asdict

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from app.api.deps import CurrentUser, RunServiceDep
from app.api.response import ok
from app.schemas.models import SelectModelReq

router = APIRouter()


@router.get("/models")
async def list_models(_identity: CurrentUser, runs: RunServiceDep) -> JSONResponse:
    """返回 ModelGate 提供的可用模型、厂商与当前选择。"""
    models, current = await runs.list_models()
    return ok({"models": [asdict(option) for option in models], "current": current})


@router.post("/models/select")
async def select_model(
    payload: SelectModelReq,
    _identity: CurrentUser,
    runs: RunServiceDep,
) -> JSONResponse:
    """切换后续运行的模型；有活动运行时返回 409，不改变当前模型。"""
    current = await runs.select_model(payload.model)
    return ok({"current": current})
