"""Chat 智能体装配包，提供单轮共享运行上下文契约。"""

from __future__ import annotations

from dataclasses import dataclass

from app.chat.schemas import RunResult
from app.chat.workspace import ChatPrincipal, WorkspaceBackend
from app.config import AppSettings


@dataclass(frozen=True)
class AgentRunContext:
    """单轮智能体装配共用的不可变运行上下文，减少跨层重复传参。"""

    principal: ChatPrincipal
    backend: WorkspaceBackend
    result: RunResult
    cfg: AppSettings
