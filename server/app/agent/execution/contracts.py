"""Agent 单轮运行契约：只读工具桥、实时事件、待落盘消息与最终状态。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol

from langchain_core.tools import BaseTool

from app.agent.llm import ModelRuntime
from app.core.config import AppSettings
from app.storage.files import AttachmentMeta

if TYPE_CHECKING:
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
class AttachmentMention:
    """按发送顺序定位的历史附件条目，仅携带模型决策所需字段。"""

    send_index: int
    message_index: int
    attachment_id: str
    filename: str
    kind: str
    path: str


class AgentToolBridge(Protocol):
    """Service 绑定当前用户与会话后提供的只读工具能力。"""

    attachments: dict[str, AttachmentMeta]

    async def list_attachments(self) -> tuple[AttachmentMention, ...]:
        """按发送顺序列出当前会话截至本轮已发送的全部附件。"""


@dataclass(frozen=True)
class LiveEvent:
    """只推送到当前连接的瞬态事件，调用方不得将其写入数据库。"""

    name: str
    data: dict[str, Any]


@dataclass(frozen=True)
class ConversationMessage:
    """一条历史事实消息的能力无关快照，供 Agent 按本轮模型能力构建上下文。"""

    id: int
    turn_id: int
    role: str
    content: str
    attachments: tuple[dict[str, Any], ...] = ()
    tool_calls: tuple[dict[str, Any], ...] = ()
    tool_call_id: str = ""
    tool_name: str = ""
    status: str = "completed"


@dataclass(frozen=True)
class ConversationSnapshot:
    """服务层提供的完整历史与附件快照，不携带模型能力或 LangChain 消息。"""

    messages: tuple[ConversationMessage, ...]
    attachments: dict[str, AttachmentMeta]
    current_turn_id: int


@dataclass(frozen=True)
class PersistMessage:
    """一条已完成模型响应或完整工具结果，字段已归一化，由服务直接落库。"""

    role: str
    content: str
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
    tools: AgentToolBridge | None = None
    process_tracker: "ProcessTracker | None" = None
    runtime: ModelRuntime | None = None
    # 默认每个运行只创建一次；子 Agent 共享同一 run_ctx，dataclasses.replace 会复制同一信号量而不是重置额度。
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
_TOOL_ROLE: ContextVar[str | None] = ContextVar("agent_tool_role", default=None)


@contextmanager
def tool_scope(role: str, run_ctx: AgentRunContext | None = None) -> Iterator[None]:
    """为单次工具调用绑定受信上下文与当前角色。"""
    tokens: list[tuple[ContextVar[Any], Any]] = [
        (_TOOL_ROLE, _TOOL_ROLE.set(role)),
    ]
    if run_ctx is not None:
        tokens.append((_RUN_CONTEXT, _RUN_CONTEXT.set(run_ctx)))
    try:
        yield
    finally:
        for variable, token in reversed(tokens):
            variable.reset(token)


def current_run_context() -> AgentRunContext | None:
    """返回当前工具调用绑定的受信运行上下文；未在 Agent 执行中时返回 None。"""
    return _RUN_CONTEXT.get()


def require_run_context() -> AgentRunContext:
    """获取必需的单轮运行上下文；缺失说明工具脱离了受信 Agent 调用链。"""
    run_ctx = current_run_context()
    if run_ctx is None:
        raise RuntimeError("当前未绑定 Agent 运行上下文")
    return run_ctx


def current_role() -> str | None:
    """返回当前工具调用所属角色，用于按角色解析授权路径与 MCP 权限。"""
    return _TOOL_ROLE.get()
