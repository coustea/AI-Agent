"""HTTP 根路由聚合与系统健康探针。"""

from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from app.api.response import fail, ok
from app.api.routes.auth import router as auth_router
from app.api.routes.chat import router as chat_router
from app.api.routes.knowledge import router as knowledge_router
from app.api.routes.models import router as models_router
from app.api.routes.profile import router as profile_router
from app.core.database import check_db_ready
from app.core.logger import error_reason, log_exception
from app.core.redis import check_redis_ready

api_router = APIRouter()


@api_router.get("/healthz")
async def healthz() -> JSONResponse:
    """存活探测接口。"""
    return ok({"status": "ok"})


@api_router.get("/readyz")
async def readyz() -> JSONResponse:
    """数据库与 Redis 就绪探测接口。"""
    try:
        await check_db_ready()
    except Exception as exc:
        log_exception(exc, "数据库就绪探测未通过；原因：{}", error_reason(exc), level="WARNING")
        return fail(503, "数据库未就绪")
    try:
        await check_redis_ready()
    except Exception as exc:
        log_exception(exc, "Redis 就绪探测未通过；原因：{}", error_reason(exc), level="WARNING")
        return fail(503, "Redis 未就绪")
    return ok({"status": "ready"})


api_router.include_router(auth_router, prefix="/api/v1", tags=["auth"])
api_router.include_router(profile_router, prefix="/api/v1", tags=["profile"])
api_router.include_router(knowledge_router, prefix="/api/v1", tags=["knowledge"])
api_router.include_router(models_router, prefix="/api/v1", tags=["models"])
api_router.include_router(chat_router, prefix="/api/v1", tags=["chat"])
