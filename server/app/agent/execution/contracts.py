"""Agent 单轮运行契约：实时事件、待落盘消息、历史快照与最终状态。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from langchain_core.tools import BaseTool

from app.agent.llm import ModelCatalog, ModelSpec
from app.chat_records import MessageHistory
from app.core.config import AppSettings

if TYPE_CHECKING:
    from deepagents.backends import CompositeBackend
    from app.agent.sandbox import ProcessTracker
    from app.agent.mcp.runtime import MCPSession

RunStatus = Literal["completed", "failed", "cancelled"]
STATUS_COMPLETED: RunStatus = "completed"
STATUS_FAILED: RunStatus = "failed"
STATUS_CANCELLED: RunStatus = "cancelled"


@dataclass(frozen=True)
class ChatPrincipal:
    """由服务层提供的用户、会话及授权目录快照。"""

    user_id: str
    conversation_id: str
    workspace_dir: Path
    memory_dir: Path


@dataclass(frozen=True)
class LiveEvent:
    """只推送到当前连接的瞬态事件，调用方不得将其写入数据库。"""

    name: str
    data: dict[str, Any]


@dataclass(frozen=True)
class PersistMessage:
    """一条已完成模型响应或完整工具结果，内容块与工具字段保持规范形态。"""

    role: str
    content_blocks: tuple[dict[str, Any], ...]
    thinking: str = ""
    tool_calls: tuple[dict[str, Any], ...] = ()
    tool_call_id: str = ""
    tool_name: str = ""


@dataclass(frozen=True)
class RunResult:
    """Agent 流的唯一终态；draft_text 为未完成时已流出的正文草稿。"""

    status: RunStatus
    error: str = ""
    error_code: str = ""
    draft_text: str = ""


AgentOutput = LiveEvent | PersistMessage | RunResult

# 并发闸门只限制同时在途的工具调用，不限制总调用次数；每次运行单独创建信号量以隔离不同会话。
SEARCH_CONCURRENCY_LIMIT = 5
REVIEW_CONCURRENCY_LIMIT = 5


@dataclass(frozen=True)
class AgentRunContext:
    """单轮 Agent 装配共用的不可变依赖集合。"""

    principal: ChatPrincipal
    cfg: AppSettings
    mcp_session: "MCPSession | None" = None
    extra_tools: tuple[BaseTool, ...] = ()
    history: MessageHistory | None = None
    process_tracker: "ProcessTracker | None" = None
    backend: "CompositeBackend | None" = None
    model: ModelSpec | None = None
    catalog: ModelCatalog | None = None
    run_id: str = ""
    # 默认每个运行只创建一次；dataclasses.replace 会复制同一信号量而不是重置额度。
    search_slots: asyncio.Semaphore = field(
        default_factory=lambda: asyncio.Semaphore(SEARCH_CONCURRENCY_LIMIT),
        compare=False,
        repr=False,
    )
    review_slots: asyncio.Semaphore = field(
        default_factory=lambda: asyncio.Semaphore(REVIEW_CONCURRENCY_LIMIT),
        compare=False,
        repr=False,
    )


@asynccontextmanager
async def search_slot() -> AsyncIterator[None]:
    """获取当前运行的检索/抓取并发许可；必须在已绑定 Agent 运行上下文的工具调用中执行。"""
    async with require_run_context().search_slots:
        yield


_RUN_CONTEXT: ContextVar[AgentRunContext | None] = ContextVar(
    "agent_run_context", default=None,
)


@contextmanager
def tool_scope(run_ctx: AgentRunContext) -> Iterator[None]:
    """为单次工具调用绑定受信运行上下文。"""
    token = _RUN_CONTEXT.set(run_ctx)
    try:
        yield
    finally:
        _RUN_CONTEXT.reset(token)


def current_run_context() -> AgentRunContext | None:
    """返回当前工具调用绑定的受信运行上下文；未在 Agent 执行中时返回 None。"""
    return _RUN_CONTEXT.get()


def require_run_context() -> AgentRunContext:
    """获取必需的单轮运行上下文；缺失说明工具脱离了受信 Agent 调用链。"""
    run_ctx = current_run_context()
    if run_ctx is None:
        raise RuntimeError("当前未绑定 Agent 运行上下文")
    return run_ctx
