"""FastAPI 应用入口：生命周期初始化、JWT 认证中间件、异常处理与模块依赖装配。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
import sys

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
    from app.auth.api import router as auth_router
    from app.auth.security import AuthError
    from app.chat import repo as chat_repo
    from app.chat.agent.tutor import TutorAgent
    from app.chat.api import router as chat_router
    from app.chat.attachments.storage import InvalidUploadError
    from app.chat.tools.mcp import load_mcp_tools
    from app.chat.service import (
        AgentUnavailableError,
        ChatService,
        ConversationBusyError,
        EmptyQuestionError,
        RegenerateUnavailableError,
    )
    from app.db import check_db_ready, close_db, init_db
    from app.middleware.jwt import JWTAuthMiddleware
    from app.profile.api import router as profile_router
    from app.response import fail, ok
except Exception as exc:
    log_exception(exc, "应用装配失败；原因：{}", error_reason(exc))
    logger.complete()
    raise SystemExit(1) from None


async def _chat_error_handler(request: Request, exc: Exception) -> JSONResponse:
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


def create_app(
    *,
    agent: TutorAgent | None = None,
    workspace_root: Path | None = None,
    memory_root: Path | None = None,
    init_database: bool = True,
) -> FastAPI:
    """构造并装配 FastAPI 应用实例（支持测试注入自定义 Agent 与隔离目录）。"""
    cfg = getattr(agent, "cfg", None) or settings
    tutor = agent if agent is not None else TutorAgent(cfg=cfg)
    ws_root = (workspace_root or cfg.chat_workspace_dir).resolve()
    mem_root = (memory_root or cfg.memory_dir).resolve()
    chat_service = ChatService(
        agent=tutor,
        workspace_root=ws_root,
        memory_root=mem_root,
    )

    @asynccontextmanager
    async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
        """初始化数据库、MCP 连接、目录与后台任务；退出时先清任务再断开 MCP。"""
        log_file = setup_logger(cfg.logs_dir, cfg.logging)
        stage = "工作目录初始化"
        try:
            async with AsyncExitStack() as stack:
                ws_root.mkdir(parents=True, exist_ok=True)
                mem_root.mkdir(parents=True, exist_ok=True)
                stage = "数据库初始化"
                if init_database:
                    await init_db()

                stage = "MCP 工具连接"
                if agent is None and isinstance(tutor, TutorAgent):
                    tutor.mcp_tools = await stack.enter_async_context(load_mcp_tools())

                stage = "后台运行恢复"
                await chat_service.start()
                try:
                    logger.info(
                        "服务启动完成 app={} model={} agent_enabled={} vision_configured={} mcp_tools={} log_file={}",
                        cfg.app_name,
                        cfg.agent.llm.model or "unconfigured",
                        tutor.enabled,
                        bool(cfg.agent.vision.model),
                        len(getattr(tutor, "mcp_tools", ())),
                        log_file,
                    )
                    logger.info(
                        "模型配置 source={} base_url={} input_modalities={} max_tokens={} timeout={}s "
                        "model_retries={} vision_model={} vision_base_url={}",
                        cfg.agent.llm.provider, cfg.agent.llm.base_url, cfg.agent.llm.input_modalities,
                        cfg.agent.llm.max_output_tokens, cfg.agent.llm.timeout, cfg.agent.execution.model_retries,
                        cfg.agent.vision.model, cfg.agent.vision.base_url,
                    )
                    stage = "服务运行"
                    yield
                finally:
                    try:
                        await chat_service.close()
                    except Exception:
                        stage = "后台任务关闭"
                        raise
                    if sys.exception() is None:
                        stage = "MCP 连接关闭"
        except Exception as exc:
            log_exception(exc, "应用生命周期失败 stage={}；原因：{}", stage, error_reason(exc))
            raise
        finally:
            try:
                await close_db()
            except Exception as exc:
                log_exception(exc, "数据库连接池关闭失败；原因：{}", error_reason(exc))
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
