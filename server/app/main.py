"""FastAPI 应用入口：生命周期初始化、JWT 认证中间件、异常处理与路由挂载。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
import os
import tempfile
from pathlib import Path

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
    from app.agent.runtime.mcp import MCPRuntime
    from app.agent.runtime.model import close_model_clients
    from app.agent.runtime.model_gate import close_model_runtime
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



def _probe_directory(path: Path, *, writable: bool) -> tuple[bool, str]:
    """用真实读写操作验证目录可用性，返回是否成功与失败详情。"""
    detail = ""
    try:
        if writable:
            path.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=path, prefix=".probe-", delete=True) as probe:
                probe.write(b"ok")
                probe.flush()
            return True, ""
        os.listdir(path)
        return True, ""
    except OSError as exc:
        owner = ""
        try:
            owner = f" owner_uid={path.stat().st_uid}"
        except OSError:
            pass
        return False, f"path={path} uid={os.getuid()}{owner} operation={'write' if writable else 'read'} error={exc}"


def _check_runtime_dirs(cfg: object) -> None:
    """启动时仅检查系统正常运行必需目录，异常时给出部署修复建议并按级别处理。"""
    writable = (
        ("chat_workspace_dir", cfg.chat_workspace_dir),
        ("memory_dir", cfg.memory_dir),
        ("personal_kb_dir", cfg.personal_kb_dir),
        ("logs_dir", cfg.logs_dir),
    )
    for name, path in writable:
        ok, detail = _probe_directory(path, writable=True)
        if not ok:
            raise RuntimeError(
                f"核心运行目录不可写（{name}）：{detail}；请使用与安装时相同的用户运行后端，或修正目录属主与权限"
            )
    ok, detail = _probe_directory(cfg.skills_dir, writable=False)
    if not ok:
        logger.warning("可选资源目录不可读（skills_dir）：{}；相关技能将不可用", detail)


def create_app() -> FastAPI:
    """装配正式运行的应用及其生命周期。"""
    cfg = settings
    mcp_runtime = MCPRuntime.load()
    tutor = TutorAgent(cfg=cfg, mcp=mcp_runtime)
    run_service = RunService(agent=tutor)

    @asynccontextmanager
    async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
        """管理密钥校验、数据库、后台运行与维护任务的启动与优雅关闭。"""
        try:
            validate_jwt_secret(cfg.jwt_secret)
            async with AsyncExitStack() as stack:
                stack.push_async_callback(close_db)
                _check_runtime_dirs(cfg)
                await init_db()
                stack.push_async_callback(close_redis)
                await init_redis(cfg.redis.url)
                stack.push_async_callback(close_model_clients)
                if tutor.enabled and hasattr(tutor, "ensure_runtime"):
                    runtime = await tutor.ensure_runtime()
                    stack.push_async_callback(close_model_runtime, runtime)
                    logger.info(
                        "ModelGate 模型规格 model={} context_window={} max_output_tokens={} tokenizer={} supports_vision={}",
                        runtime.spec.model,
                        runtime.spec.context_window,
                        runtime.spec.max_output_tokens,
                        runtime.spec.tokenizer,
                        runtime.spec.supports_vision,
                    )
                if mcp_runtime is not None:
                    stack.push_async_callback(mcp_runtime.aclose)
                stack.push_async_callback(run_service.close)
                await run_service.start()
                await stack.enter_async_context(maintenance_loop(cfg))
                logger.info(
                    "服务启动 app={} model={}",
                    cfg.app_name,
                    cfg.agent.llm.model,
                )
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
