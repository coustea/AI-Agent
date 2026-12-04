"""Chat 智能体装配包，提供单轮共享运行上下文契约。"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path

from langchain_core.tools import BaseTool

from app.chat.schemas import RunResult
from app.chat.workspace import ChatPrincipal
from app.config import AppSettings


@dataclass(frozen=True)
class AgentRunContext:
    """单轮智能体装配共用的不可变运行上下文，减少跨层重复传参。"""

    principal: ChatPrincipal
    result: RunResult
    cfg: AppSettings
    mcp_tools: tuple[BaseTool, ...] = ()
    file_locks: dict[Path, asyncio.Lock] = field(default_factory=dict)
