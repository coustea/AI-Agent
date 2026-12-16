"""FastAPI 应用入口：生命周期初始化、JWT 认证中间件、异常处理与路由挂载。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from loguru import logger

from app.core.logger import error_reason, log_exception, setup_console_logger, setup_logger

# 配置校验和客户端构建发生前，启动错误也必须经过同一脱敏出口。
setup_console_logger()
try:
    from app.core.config import settings

    setup_logger(settings.logs_dir, settings.logging)
    from app.agent.roles.tutor import TutorAgent
    from app.agent.runtime.model import close_model_clients
    from app.agent.runtime.providers import describe_endpoint_protocol, protocol_warnings
    from app.agent.tools.mcp import load_mcp_tools
    from app.api.middleware.jwt import JWTAuthMiddleware, RequestLogMiddleware
    from app.api.response import fail
    from app.api.router import api_router
    from app.core.database import close_db, init_db
    from app.core.redis import close_redis, init_redis
    from app.core.security import AuthError, validate_jwt_secret
    from app.repositories import chat as chat_repo
    from app.services.auth import (
        EmailTakenError,
        InvalidCredentialsError,
        UserDisabledError,
        UserNotFoundError,
    )
    from app.services.knowledge import KnowledgeNotFoundError
    from app.services.maintenance import maintenance_loop
    from app.services.runs import (
        AgentUnavailableError,
        ConversationBusyError,
        EmptyQuestionError,
        RegenerateUnavailableError,
        RunService,
    )
    from app.storage.files import InvalidUploadError
    from app.storage.workspace import UnsafePathError
except Exception as exc:
    log_exception(exc, "应用装配失败；原因：{}", error_reason(exc))
    logger.complete()
    raise SystemExit(1) from None


_DOMAIN_ERRORS = {
    AgentUnavailableError: 503,
    ConversationBusyError: 409,
    EmailTakenError: 409,
    InvalidCredentialsError: 401,
    UserDisabledError: 403,
    UserNotFoundError: 404,
    EmptyQuestionError: 400,
    RegenerateUnavailableError: 400,
    InvalidUploadError: 400,
    UnsafePathError: 400,
    KnowledgeNotFoundError: 404,
    chat_repo.ConversationNotFoundError: 404,
    chat_repo.AttachmentNotFoundError: 400,
    ValueError: 400,
}


async def _domain_error_handler(request: Request, exc: Exception) -> JSONResponse:
    """统一将领域异常映射为标准 HTTP 错误信封（兼容异常子类）。"""
    status = _DOMAIN_ERRORS.get(type(exc))
    if status is None:
        status = next((code for exc_cls, code in _DOMAIN_ERRORS.items() if isinstance(exc, exc_cls)), 400)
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


def create_app() -> FastAPI:
    """装配正式运行的应用及其生命周期。"""
    cfg = settings
    tutor = TutorAgent(cfg=cfg)
    ws_root = cfg.chat_workspace_dir
    mem_root = cfg.memory_dir
    kb_root = cfg.personal_kb_dir
    run_service = RunService(agent=tutor)

    @asynccontextmanager
    async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
        """管理密钥校验、数据库、MCP 工具、后台运行与维护任务的启动与优雅关闭。"""
        try:
            validate_jwt_secret(cfg.jwt_secret)
            async with AsyncExitStack() as stack:
                stack.push_async_callback(close_db)
                ws_root.mkdir(parents=True, exist_ok=True)
                mem_root.mkdir(parents=True, exist_ok=True)
                kb_root.mkdir(parents=True, exist_ok=True)
                await init_db()
                stack.push_async_callback(close_redis)
                await init_redis(cfg.redis.url)
                stack.push_async_callback(close_model_clients)
                tutor.mcp_tools = await stack.enter_async_context(load_mcp_tools())
                stack.push_async_callback(run_service.close)
                await run_service.start()
                await stack.enter_async_context(maintenance_loop(cfg))
                logger.info(
                    "服务启动 app={} model={} mcp_tools={}",
                    cfg.app_name,
                    cfg.agent.llm.model,
                    len(tutor.mcp_tools),
                )
                if cfg.agent.llm.enabled:
                    logger.info(
                        "主模型协议（思考开启） {}",
                        describe_endpoint_protocol(cfg.agent.llm, enable_thinking=True),
                    )
                    logger.info(
                        "主模型协议（思考关闭/摘要） {}",
                        describe_endpoint_protocol(cfg.agent.llm, enable_thinking=False),
                    )
                    for warning in protocol_warnings(cfg.agent.llm):
                        logger.warning("主模型参数提示：{}", warning)
                if cfg.agent.vision.enabled:
                    logger.info(
                        "视觉模型协议 {}",
                        describe_endpoint_protocol(
                            cfg.agent.vision,
                            enable_thinking=cfg.agent.vision.enable_thinking,
                        ),
                    )
                    for warning in protocol_warnings(
                        cfg.agent.vision,
                        default_thinking=cfg.agent.vision.enable_thinking,
                    ):
                        logger.warning("视觉模型参数提示：{}", warning)
                yield
        except Exception as exc:
            log_exception(exc, "应用生命周期失败；原因：{}", error_reason(exc))
            raise
        finally:
            logger.info("应用生命周期结束 app={}", cfg.app_name)
            await logger.complete()

    application = FastAPI(title=cfg.app_name, lifespan=_lifespan)
    application.state.cfg = cfg
    application.state.run_service = run_service
    # 中间件按后注册先执行顺序包裹：CORS -> RequestLog -> JWTAuth -> Router。
    application.add_middleware(JWTAuthMiddleware)
    application.add_middleware(RequestLogMiddleware)
    application.add_middleware(
        CORSMiddleware,
        allow_origins=list(cfg.security.cors_origins),
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Request-ID"],
    )
    application.add_exception_handler(AuthError, _auth_error_handler)
    application.add_exception_handler(RequestValidationError, _validation_error_handler)
    application.add_exception_handler(HTTPException, _http_exception_handler)
    for error in _DOMAIN_ERRORS:
        application.add_exception_handler(error, _domain_error_handler)

    application.include_router(api_router)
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
