"""FastAPI 应用入口：生命周期初始化、JWT 认证中间件、异常处理与模块依赖装配。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager

from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from loguru import logger

from app.logger import error_reason, log_exception, setup_console_logger, setup_logger

# 配置校验和客户端构建发生前，启动错误也必须经过同一脱敏出口。
setup_console_logger()
try:
    from app.config import settings

    setup_logger(settings.logs_dir, settings.logging)
    from app.agent.tools.mcp import load_mcp_tools
    from app.agent.tutor import TutorAgent
    from app.attachments.storage import InvalidUploadError
    from app.controllers.auth import router as auth_router
    from app.controllers.chat import router as chat_router
    from app.controllers.profile import router as profile_router
    from app.db import check_db_ready, close_db, init_db
    from app.middleware.jwt import JWTAuthMiddleware
    from app.repositories import chat as chat_repo
    from app.response import fail, ok
    from app.security import AuthError
    from app.services.chat import (
        AgentUnavailableError,
        ChatService,
        ConversationBusyError,
        EmptyQuestionError,
        RegenerateUnavailableError,
    )
except Exception as exc:
    log_exception(exc, "应用装配失败；原因：{}", error_reason(exc))
    logger.complete()
    raise SystemExit(1) from None


_CHAT_ERRORS = {
    AgentUnavailableError: 503,
    ConversationBusyError: 409,
    EmptyQuestionError: 400,
    RegenerateUnavailableError: 400,
    InvalidUploadError: 400,
    chat_repo.ConversationNotFoundError: 404,
    chat_repo.AttachmentNotFoundError: 400,
}


async def _chat_error_handler(request: Request, exc: Exception) -> JSONResponse:
    """在 SSE 建立前统一转换明确的 Chat 领域异常。"""
    return fail(_CHAT_ERRORS[type(exc)], str(exc))


async def _auth_error_handler(request: Request, exc: AuthError) -> JSONResponse:
    """将 AuthError 统一转换为 401 标准错误信封。"""
    return fail(401, str(exc))


async def _validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    """将请求参数校验异常转换为 400 响应。"""
    errors = exc.errors()
    first = errors[0].get("msg", "请求参数不合法") if errors else "请求参数不合法"
    request.state.validation_fields = [error["loc"] for error in errors]
    return fail(400, str(first))


async def _http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
    """将 FastAPI HTTPException 统一映射为标准信封。"""
    return fail(exc.status_code, str(exc.detail))


system_router = APIRouter()


@system_router.get("/healthz")
async def healthz() -> JSONResponse:
    """存活探测接口。"""
    return ok({"status": "ok"})


@system_router.get("/readyz")
async def readyz() -> JSONResponse:
    """数据库就绪探测接口。"""
    try:
        await check_db_ready()
    except Exception as exc:
        log_exception(exc, "数据库就绪探测未通过；原因：{}", error_reason(exc), level="WARNING")
        return fail(503, "数据库未就绪")
    return ok({"status": "ready"})


def create_app() -> FastAPI:
    """装配正式运行的应用及其生命周期。"""
    cfg = settings
    tutor = TutorAgent(cfg=cfg)
    ws_root = cfg.chat_workspace_dir
    mem_root = cfg.memory_dir
    chat_service = ChatService(agent=tutor)

    @asynccontextmanager
    async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            async with AsyncExitStack() as stack:
                stack.push_async_callback(close_db)
                ws_root.mkdir(parents=True, exist_ok=True)
                mem_root.mkdir(parents=True, exist_ok=True)
                await init_db()
                tutor.mcp_tools = await stack.enter_async_context(load_mcp_tools())
                stack.push_async_callback(chat_service.close)
                await chat_service.start()
                logger.info("服务启动 app={} model={} mcp_tools={}", cfg.app_name, cfg.agent.llm.model, len(tutor.mcp_tools))
                yield
        except Exception as exc:
            log_exception(exc, "应用生命周期失败；原因：{}", error_reason(exc))
            raise
        finally:
            logger.info("应用生命周期结束 app={}", cfg.app_name)
            await logger.complete()

    application = FastAPI(title=cfg.app_name, lifespan=_lifespan)
    application.state.memory_root = mem_root
    application.state.chat_service = chat_service
    application.add_middleware(JWTAuthMiddleware)
    application.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Request-ID"],
    )
    application.add_exception_handler(AuthError, _auth_error_handler)
    application.add_exception_handler(RequestValidationError, _validation_error_handler)
    application.add_exception_handler(HTTPException, _http_exception_handler)
    for error in _CHAT_ERRORS:
        application.add_exception_handler(error, _chat_error_handler)

    application.include_router(system_router)
    application.include_router(auth_router, prefix="/api/v1", tags=["auth"])
    application.include_router(profile_router, prefix="/api/v1", tags=["profile"])
    application.include_router(chat_router, prefix="/api/v1", tags=["chat"])
    return application


try:
    app = create_app()
except Exception as exc:
    log_exception(exc, "应用构建失败；原因：{}", error_reason(exc))
    logger.complete()
    raise SystemExit(1) from None


def main() -> None:
    """以单进程启动后端服务，禁用文件监听、自动重载与多 Worker。"""
    import uvicorn

    # 直接传应用实例：避免 Uvicorn 按导入字符串再次导入模块并重复构建应用。
    uvicorn.run(
        app,
        host=settings.host,
        port=settings.port,
        reload=False,
        workers=1,
        log_config=None,
        access_log=False,
    )


if __name__ == "__main__":
    main()
