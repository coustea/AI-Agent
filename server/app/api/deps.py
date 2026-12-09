"""FastAPI HTTP 路由共享依赖声明。"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

from fastapi import Depends, Request
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.database import get_session
from app.core.security import AuthIdentity, get_current_user
from app.models import AgentRun
from app.services.runs import RunService


async def require_current_user() -> AuthIdentity:
    """在事件循环内读取当前请求已认证的用户身份。"""
    return get_current_user()


async def get_memory_root(request: Request) -> Path:
    """从应用状态获取当前学习记忆根目录。"""
    return request.app.state.memory_root


async def get_run_service(request: Request) -> RunService:
    """从 FastAPI 应用状态读取单例 RunService。"""
    return request.app.state.run_service


DbSession = Annotated[AsyncSession, Depends(get_session)]
CurrentUser = Annotated[AuthIdentity, Depends(require_current_user)]
MemoryRoot = Annotated[Path, Depends(get_memory_root)]
RunServiceDep = Annotated[RunService, Depends(get_run_service)]


async def get_event_run(
    run_id: str,
    identity: CurrentUser,
    runs: RunServiceDep,
) -> AgentRun:
    """在 SSE 响应头发送前完成运行归属校验，确保越权请求返回 404。"""
    return await runs.get_run(identity.user_id, run_id)


EventRunDep = Annotated[AgentRun, Depends(get_event_run)]
