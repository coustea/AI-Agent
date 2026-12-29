"""FastAPI HTTP 路由共享依赖声明。"""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Request
from sqlmodel.ext.asyncio.session import AsyncSession

from app.config.config import AppSettings
from app.core.database import get_session
from app.core.security import AuthIdentity, get_current_user
from app.services.runs import RunService


async def _current_user() -> AuthIdentity:
    """在事件循环内读取已认证用户身份，避免 FastAPI 为同步依赖切换线程池。"""
    return get_current_user()


async def get_settings(request: Request) -> AppSettings:
    """从 FastAPI 应用状态读取当前生效的配置快照，解除非运行路由对 RunService 的依赖。"""
    return request.app.state.cfg


async def get_run_service(request: Request) -> RunService:
    """从 FastAPI 应用状态读取单例 RunService。"""
    return request.app.state.run_service


DbSession = Annotated[AsyncSession, Depends(get_session)]
CurrentUser = Annotated[AuthIdentity, Depends(_current_user)]
SettingsDep = Annotated[AppSettings, Depends(get_settings)]
RunServiceDep = Annotated[RunService, Depends(get_run_service)]
