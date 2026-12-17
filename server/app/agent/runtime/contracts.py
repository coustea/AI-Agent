"""Agent 单轮输入、只读附件查询与单一输出流契约；不依赖 HTTP 模型或数据库。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol

from langchain_core.messages import BaseMessage
from langchain_core.tools import BaseTool

from app.agent.runtime.model_gate import ModelRuntime
from app.core.config import AppSettings
from app.storage.personal_kb import PersonalKnowledgeHit

if TYPE_CHECKING:
    from app.agent.runtime.backend import ProcessTracker
    from app.agent.runtime.mcp import MCPSession

# 本轮运行的三种终态；取消与失败分开统计，便于业务层决定是否允许重试。
RunStatus = Literal["completed", "failed", "cancelled"]
# review 表示视觉工具直接产出的分析，model 表示模型回答末尾结构化标注声明的分析。
AnalysisSource = Literal["review", "model"]
# single 表示单附件结论，multi 表示多附件联合分析。
AnalysisScope = Literal["single", "multi"]
# 常量集中导出，流归并层与业务层共用同一套字面量，避免拼写漂移。
STATUS_COMPLETED: RunStatus = "completed"
STATUS_FAILED: RunStatus = "failed"
STATUS_CANCELLED: RunStatus = "cancelled"


@dataclass(frozen=True)
class ChatPrincipal:
    """由业务层提供的用户、会话及授权目录快照。"""

    user_id: str
    conversation_id: str
    workspace_dir: Path
    memory_dir: Path


@dataclass(frozen=True)
class AttachmentAnalysisRecord:
    """可供 Agent 只读查询的历史附件分析记录。"""

    analysis_id: int
    user_message_id: int
    assistant_message_id: int
    source: str
    agent: str
    scope: str
    question: str
    result: str
    related_attachment_ids: tuple[str, ...] = ()
    created_at: str = ""


@dataclass(frozen=True)
class AttachmentMention:
    """按会话用户消息与块顺序定位的历史附件发送记录。"""

    send_index: int
    kind_index: int
    message_id: int
    message_index: int
    block_index: int
    message_excerpt: str
    attachment_id: str
    filename: str
    kind: str
    mime: str
    size: int
    path: str
    extracted_path: str
    text_length: int
    extract_error: str
    send_count: int
    analysis_count: int
    analyses: tuple[AttachmentAnalysisRecord, ...] = ()


@dataclass(frozen=True)
class AttachmentQueryResult:
    """历史附件只读查询结果。"""

    total_sends: int
    total_files: int
    matched_count: int
    items: tuple[AttachmentMention, ...]


class AttachmentFinder(Protocol):
    """由 Service 绑定用户、会话与可见消息边界的附件只读查询函数契约。"""

    def __call__(
        self,
        *,
        query: str = "",
        kind: str = "all",
        attachment_id: str = "",
        position: int | None = None,
        message_position: int | None = None,
        include_analyses: bool = False,
        limit: int = 10,
        analyses_limit: int = 5,
    ) -> Awaitable[AttachmentQueryResult]:
        """按消息发送顺序与条件查询当前会话已发送附件。"""


# 按需异步解析附件 ID、原件路径或提取全文路径为截至本轮已发送的 attachment_id；未发送或越权返回 None。
AttachmentResolver = Callable[[str], Awaitable[str | None]]


class PersonalKnowledgeFinder(Protocol):
    """由 Service 绑定当前用户的个人知识库只读检索契约。"""

    def __call__(
        self,
        *,
        query: str,
        collection_id: str = "",
        limit: int = 4,
    ) -> Awaitable[list[PersonalKnowledgeHit]]:
        """在当前用户个人知识库中执行混合检索。"""


@dataclass(frozen=True)
class AttachmentAnalysisDraft:
    """由工具或智能体在本轮产出的待持久化附件分析分组。"""

    attachment_ids: tuple[str, ...]
    source: AnalysisSource
    agent: str
    scope: AnalysisScope = "single"
    prompt: str = ""
    result_text: str | None = None
    tool_call_id: str | None = None


@dataclass(frozen=True)
class StreamEvent:
    """需要转发或持久化给前端的流式事件。"""

    name: str
    data: dict[str, Any]


@dataclass(frozen=True)
class ContextSnapshot:
    """已完成归一化与网关计量的上下文快照，由 build_snapshot 唯一构造；不是调用 Usage。"""

    messages: list[BaseMessage]
    tokens: int
    breakdown: dict[str, int]


@dataclass(frozen=True)
class RunCheckpoint:
    """工具步骤或上下文压缩边界的检查点，直接携带已定稿快照。"""

    snapshot: ContextSnapshot


@dataclass(frozen=True)
class RunOutcome:
    """本轮运行的唯一最终结果载荷（仅提交一次）。"""

    status: RunStatus
    final_message: BaseMessage | None = None
    partial_text: str = ""
    error: str = ""
    retryable: bool = False
    exception: Exception | None = None
    snapshot: ContextSnapshot | None = None
    # 网关计量快照（当前上下文输入与分类构成），仅用于上下文展示与断点保存，不是调用 Usage。
    context_tokens: int = 0
    context_breakdown: dict[str, int] | None = None
    tool_calls: tuple[str, ...] = ()
    peak_concurrency: int = 0
    thinking_ms: int = 0
    analyses: tuple[AttachmentAnalysisDraft, ...] = ()


AgentOutput = StreamEvent | RunCheckpoint | RunOutcome


@dataclass(frozen=True)
class AgentRunContext:
    """单轮智能体装配共用的不可变运行上下文，减少跨层重复传参。"""

    principal: ChatPrincipal
    cfg: AppSettings
    mcp_session: "MCPSession | None" = None
    extra_tools: tuple[BaseTool, ...] = ()
    find_attachments: AttachmentFinder | None = None
    resolve_attachment: AttachmentResolver | None = None
    search_personal_knowledge: PersonalKnowledgeFinder | None = None
    process_tracker: ProcessTracker | None = None
    runtime: ModelRuntime | None = None
