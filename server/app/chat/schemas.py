"""Chat HTTP DTO、统一运行状态及单轮结果契约。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from langchain_core.messages import BaseMessage
from pydantic import BaseModel, ConfigDict, Field

AgentEvent = tuple[str, dict[str, Any]]

RunStatus = Literal["running", "completed", "failed", "cancelled"]
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"


class CreateConversationReq(BaseModel):
    """创建会话请求参数。"""

    title: str = Field(default="", max_length=200)


class RenameConversationReq(BaseModel):
    """重命名会话标题请求参数。"""

    title: str = Field(min_length=1, max_length=200)


class StartRunReq(BaseModel):
    """统一启动提问或重新生成；前端只允许控制本轮是否开启思考。"""

    model_config = ConfigDict(extra="forbid")

    content: str | None = Field(default=None, max_length=20000)
    attachment_ids: list[str] = Field(default_factory=list, max_length=10)
    enable_thinking: bool = False


class ContextBreakdownResp(BaseModel):
    """对话上下文各组成部分 Token 估算明细。"""

    system: int = 0
    tools: int = 0
    summary: int = 0
    user: int = 0
    assistant: int = 0
    tool_results: int = 0


class ConversationResp(BaseModel):
    """会话列表项及创建成功响应。"""

    id: str
    title: str
    context_tokens: int = 0
    context_window: int = 0
    context_breakdown: ContextBreakdownResp | None = None
    created_at: datetime
    updated_at: datetime


class AttachmentBrief(BaseModel):
    """历史消息内联展示的附件轻量摘要。"""

    id: str
    filename: str
    kind: str
    mime: str
    size: int
    download_url: str


class AttachmentResp(AttachmentBrief):
    """附件上传完成响应（含预提取字数与非阻断提取警告）。"""

    text_length: int = 0
    extract_error: str = ""


class AttachmentLookupReq(BaseModel):
    """按当前会话查询已经上传且原件完整的附件。"""

    conversation_id: str = Field(min_length=1, max_length=36)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size: int = Field(gt=0)


class ToolStepResp(BaseModel):
    """历史消息时间线中的单次工具调用记录。"""

    call_id: str
    name: str
    agent: str = "tutor"
    parent_call_id: str | None = None
    args: dict[str, Any] = Field(default_factory=dict)
    result: str = ""
    status: RunStatus = "running"


class MessageBlockResp(BaseModel):
    """历史消息时间线中的有序内容块（正文段或工具调用组）。"""

    type: Literal["text", "tools"]
    text: str | None = None
    steps: list[ToolStepResp] | None = None


class MessageResp(BaseModel):
    """面向前端渲染的可见历史问答消息项。"""

    id: int
    role: str
    content: str
    status: str
    tokens: int = 0
    attachment_ids: list[str] | None = None
    attachments: list[AttachmentBrief] | None = None
    blocks: list[MessageBlockResp] | None = None
    usage: dict[str, Any] | None = None
    run_id: str | None = None
    error: str = ""
    created_at: datetime


class OutputFileResp(BaseModel):
    """会话 output 目录内可下载产物的元数据。"""

    name: str
    path: str
    size: int
    modified_at: datetime
    download_url: str



@dataclass
class RunResult:
    """本轮回答、执行轨迹与有效上下文；展示记录剥离思考，内部快照保留协议字段。"""

    final_message: BaseMessage | None = None
    run_id: str | None = None
    thinking_ms: int = 0
    status: RunStatus = "running"
    message_id: int = 0
    tool_calls: list[str] = field(default_factory=list)
    model_calls: int = 0
    model_usage: dict[str, dict[str, int]] = field(default_factory=dict)
    transcript: list[BaseMessage] = field(default_factory=list)
    context_messages: list[BaseMessage] | None = None
    partial_text: str = ""
    error: str = ""
    context_tokens: int = 0
    context_breakdown: dict[str, int] | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    # 供应商支持的提示缓存命中量，用于判断重复上下文是否真的被复用。
    cached_tokens: int = 0
    # 实际同时执行的最大工具调用数，用于验证并发委派是否真的生效。
    peak_concurrency: int = 0
    elapsed_ms: int = 0

    @property
    def usage_complete(self) -> bool:
        """判断本轮所有模型调用是否均收到了供应商真实 usage。"""
        return (
            self.model_calls > 0
            and sum(item.get("usage_calls", 0) for item in self.model_usage.values())
            == self.model_calls
        )
