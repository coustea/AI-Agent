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
    from app.config.config import settings

    setup_logger(settings.logs_dir, settings.logging)
    from app.agent.roles.tutor import TutorAgent
    from app.agent.sandbox import probe_os_sandbox
    from app.agent.mcp.runtime import MCPRuntime
    from app.agent.llm import ModelError, validate_model_config
    from app.api.middleware.jwt import JWTAuthMiddleware, RequestLogMiddleware
    from app.api.response import fail
    from app.api.router import api_router
    from app.core.database import close_db, init_db
    from app.core.security import AuthError, validate_jwt_secret
    from app.repositories.attachments import AttachmentNotFoundError
    from app.repositories.conversation import ConversationNotFoundError
    from app.repositories.messages import TurnNotFoundError
    from app.repositories.runs import RunNotFoundError
    from app.services.account import (
        EmailTakenError,
        InvalidCredentialsError,
        UserDisabledError,
        UserNotFoundError,
    )
    from app.rag.service import KnowledgeNotFoundError
    from app.services import models as model_service
    from app.services.learner_profile import LearnerProfileUpdater
    from app.services.runs import (
        RegenerateUnavailableError,
        RunConflictError,
        RunService,
    )
    from app.storage.files import InvalidUploadError
    from app.storage.workspace import UnsafePathError
except Exception as exc:
    log_exception(exc, "应用装配失败；原因：{}", error_reason(exc))
    logger.complete()
    raise SystemExit(1) from None


_DOMAIN_ERRORS = {
    ModelError: 503,
    EmailTakenError: 409,
    InvalidCredentialsError: 401,
    UserDisabledError: 403,
    UserNotFoundError: 404,
    RegenerateUnavailableError: 400,
    TurnNotFoundError: 404,
    RunConflictError: 409,
    InvalidUploadError: 400,
    UnsafePathError: 400,
    KnowledgeNotFoundError: 404,
    ConversationNotFoundError: 404,
    RunNotFoundError: 404,
    AttachmentNotFoundError: 400,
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
    """将请求参数校验异常转换为 400 响应，屏蔽原始英文校验文本。"""
    errors = exc.errors()
    first = str(errors[0].get("msg", "")).strip() if errors else ""
    request.state.validation_fields = [error["loc"] for error in errors]
    message = (
        first
        if first and any("\u4e00" <= ch <= "\u9fff" for ch in first)
        else "请求参数格式不正确，请检查输入后重试"
    )
    return fail(400, message)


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
        ("chroma_dir", cfg.chroma_dir),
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
    if cfg.agent.execution.sandbox == "required":
        probe_os_sandbox(cfg.chat_workspace_dir)
    else:
        logger.warning("OS 级沙箱已显式关闭（agent.execution.sandbox=disabled），Shell 子进程将不具备内核级隔离")


def create_app() -> FastAPI:
    """装配正式运行的应用及其生命周期。"""
    cfg = settings
    # 主模型与视觉模型配置错误必须阻止应用启动，避免请求期才暴露模型缺失。
    validate_model_config(cfg)
    mcp_runtime = MCPRuntime.load()
    tutor = TutorAgent(
        cfg=cfg,
        mcp=mcp_runtime,
        model_selector=model_service.get_selected_model,
    )
    run_service = RunService(
        agent=tutor,
        profile_updater=LearnerProfileUpdater(cfg, model_for=tutor.resolve_model_spec),
    )

    @asynccontextmanager
    async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
        """管理密钥校验、数据库与后台运行的启动与优雅关闭。"""
        try:
            validate_jwt_secret(cfg.jwt_secret)
            async with AsyncExitStack() as stack:
                stack.push_async_callback(close_db)
                _check_runtime_dirs(cfg)
                await init_db()
                if mcp_runtime is not None:
                    stack.push_async_callback(mcp_runtime.aclose)
                stack.push_async_callback(run_service.close)
                await run_service.start()
                logger.info("服务启动 app={}", cfg.app_name)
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
