"""FastAPI 应用入口：生命周期初始化、JWT 认证中间件、异常处理与模块依赖装配。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from loguru import logger

from app.auth.api import router as auth_router
from app.auth.security import AuthError
from app.chat import repo as chat_repo
from app.chat.agent.tutor import TutorAgent
from app.chat.api import router as chat_router
from app.chat.attachments.storage import InvalidUploadError
from app.chat.attachments.vision import VisionClient
from app.chat.model import build_chat_model
from app.chat.tools.mcp import load_mcp_tools
from app.chat.service import (
    AgentUnavailableError,
    ChatService,
    ConversationBusyError,
    EmptyQuestionError,
    RegenerateUnavailableError,
)
from app.config import settings
from app.db import check_db_ready, init_db
from app.logger import error_reason, setup_logger
from app.middleware.jwt import JWTAuthMiddleware
from app.profile.api import router as profile_router
from app.response import fail, ok


async def _chat_error_handler(_request: Request, exc: Exception) -> JSONResponse:
    """在 SSE 建立前统一转换明确的 Chat 领域异常。"""
    status = {
        AgentUnavailableError: 503,
        ConversationBusyError: 409,
        EmptyQuestionError: 400,
        RegenerateUnavailableError: 400,
        InvalidUploadError: 400,
        chat_repo.ConversationNotFoundError: 404,
        chat_repo.AttachmentNotFoundError: 400,
    }[type(exc)]
    return fail(status, str(exc))


async def _auth_error_handler(_request: Request, exc: AuthError) -> JSONResponse:
    """将 AuthError 统一转换为 401 标准错误信封。"""
    return fail(401, str(exc))


async def _validation_error_handler(_request: Request, exc: RequestValidationError) -> JSONResponse:
    """将请求参数校验异常转换为 400 响应。"""
    errors = exc.errors()
    first = errors[0].get("msg", "请求参数不合法") if errors else "请求参数不合法"
    return fail(400, str(first))


async def _http_exception_handler(_request: Request, exc: HTTPException) -> JSONResponse:
    """将 FastAPI HTTPException 统一映射为标准信封。"""
    return fail(exc.status_code, str(exc.detail))


async def _unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """兜底未捕获异常，记录完整堆栈并防止对外泄露内部细节。"""
    logger.opt(exception=exc).error(
        "未捕获异常 {} {}；原因：{}；影响：返回 HTTP 500",
        request.method,
        request.url.path,
        error_reason(exc),
    )
    return fail(500, "服务内部错误，请稍后重试")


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
        logger.opt(exception=exc).warning(
            "数据库就绪探测未通过；原因：{}；影响：返回 HTTP 503", error_reason(exc)
        )
        return fail(503, "数据库未就绪")
    return ok({"status": "ready"})


def create_app(
    *,
    agent: TutorAgent | None = None,
    workspace_root: Path | None = None,
    memory_root: Path | None = None,
    init_database: bool = True,
) -> FastAPI:
    """构造并装配 FastAPI 应用实例（支持测试注入自定义 Agent 与隔离目录）。"""
    ws_root = (workspace_root or settings.chat_workspace_dir).resolve()
    mem_root = (memory_root or settings.memory_dir).resolve()
    tutor = agent if agent is not None else TutorAgent(cfg=settings)
    vision = VisionClient(settings.vision_model)
    chat_service = ChatService(
        agent=tutor,
        workspace_root=ws_root,
        memory_root=mem_root,
        vision=vision,
        planner_model=build_chat_model(settings),
    )

    @asynccontextmanager
    async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
        """初始化数据库、目录与 MCP 连接，退出时先清理任务再释放连接和日志。"""
        log_file = setup_logger()
        ws_root.mkdir(parents=True, exist_ok=True)
        mem_root.mkdir(parents=True, exist_ok=True)
        if init_database:
            await init_db()
        async with AsyncExitStack() as stack:
            if agent is None:
                tutor.mcp_tools = await stack.enter_async_context(load_mcp_tools())
                logger.info(
                    "MCP 工具已注册 count={} tools={}",
                    len(tutor.mcp_tools), [tool.name for tool in tutor.mcp_tools],
                )
            await chat_service.start()
            logger.info(
                "服务启动完成 app={} model={}/{} agent_enabled={} vision_enabled={} log_file={}",
                settings.app_name,
                settings.text_model.provider or "default",
                settings.text_model.model_name or "unconfigured",
                tutor.enabled,
                vision.enabled,
                log_file,
            )
            try:
                yield
            finally:
                await chat_service.close()
        logger.info("服务正在关闭 app={}", settings.app_name)
        await logger.complete()

    application = FastAPI(title=settings.app_name, lifespan=_lifespan)
    application.state.memory_root = mem_root
    application.state.chat_service = chat_service
    application.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    application.add_middleware(JWTAuthMiddleware)
    application.add_exception_handler(AuthError, _auth_error_handler)
    application.add_exception_handler(RequestValidationError, _validation_error_handler)
    application.add_exception_handler(HTTPException, _http_exception_handler)
    application.add_exception_handler(Exception, _unhandled_exception_handler)
    for error in (
        AgentUnavailableError,
        ConversationBusyError,
        EmptyQuestionError,
        RegenerateUnavailableError,
        InvalidUploadError,
        chat_repo.ConversationNotFoundError,
        chat_repo.AttachmentNotFoundError,
    ):
        application.add_exception_handler(error, _chat_error_handler)

    application.include_router(system_router)
    application.include_router(auth_router, prefix="/api/v1", tags=["auth"])
    application.include_router(profile_router, prefix="/api/v1", tags=["profile"])
    application.include_router(chat_router, prefix="/api/v1", tags=["chat"])
    return application


app = create_app()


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
    )


if __name__ == "__main__":
    main()
