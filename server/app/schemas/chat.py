"""会话、消息、附件和运行请求的 HTTP 数据模型。"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class CreateConversationReq(BaseModel):
    """创建会话请求参数。"""

    title: str = Field(default="", max_length=200)


class RenameConversationReq(BaseModel):
    """重命名会话标题请求参数。"""

    title: str = Field(min_length=1, max_length=200)


class TextContent(BaseModel):
    """用户输入的原始文字。"""

    type: Literal["text"]
    text: str = Field(max_length=20000)


class AttachmentContent(BaseModel):
    """已上传图片或文件的引用，不接收图片二进制。"""

    type: Literal["image", "file"]
    attachment_id: str


class SendRunReq(BaseModel):
    """发送有序的文字、图片或文件内容块。"""

    model_config = ConfigDict(extra="forbid")

    action: Literal["send"]
    content: list[TextContent | AttachmentContent] = Field(min_length=1, max_length=50)
    enable_thinking: bool = False


class RegenerateRunReq(BaseModel):
    """使用会话保存的上轮提问及输入快照重新生成。"""

    model_config = ConfigDict(extra="forbid")
    action: Literal["regenerate"]
    enable_thinking: bool = False


class ResumeRunReq(BaseModel):
    """从最新工作记忆断点继续执行未完成的上一轮对话（无断点时自动回退至上轮提问起点）。"""

    model_config = ConfigDict(extra="forbid")
    action: Literal["resume"]
    enable_thinking: bool = False


StartRunReq = Annotated[SendRunReq | RegenerateRunReq | ResumeRunReq, Field(discriminator="action")]


class ContextBreakdownResp(BaseModel):
    """对话上下文的网关计量快照构成（非调用 Usage 统计）。"""

    system: int = 0
    tools: int = 0
    summary: int = 0
    user: int = 0
    assistant: int = 0
    tool_results: int = 0


class ActiveRunBrief(BaseModel):
    """会话列表内展示的活跃运行摘要。"""

    id: str
    status: str
    action: str
    created_at: datetime


class RunResp(BaseModel):
    """对外暴露的 Agent 运行状态响应，隐藏内部锁键等数据库字段。

    usage 为整轮 Run 的累计 Usage（来自 ModelGate 按 run_id 查询，Mentorly 不本地累计或持久化）。
    """

    id: str
    conversation_id: str
    user_message_id: int | None = None
    assistant_message_id: int | None = None
    status: str
    action: str
    enable_thinking: bool = False
    error: str = ""
    # ModelGate RunUsage 聚合：model_calls/pending_calls/unknown_calls/input|output|total_tokens/
    # cached_tokens/complete/usage_source；网关不可用时为 None。
    usage: dict[str, Any] | None = None
    elapsed_ms: int = 0
    thinking_ms: int = 0
    created_at: datetime
    finished_at: datetime | None = None


class ConversationResp(BaseModel):
    """会话列表项及创建成功响应。"""

    id: str
    title: str
    context_tokens: int = 0
    context_window: int = 0
    context_breakdown: ContextBreakdownResp | None = None
    active_run: ActiveRunBrief | None = None
    created_at: datetime
    updated_at: datetime


class AttachmentResp(BaseModel):
    """附件上传与历史消息内联展示共用的响应（含预提取字数与非阻断提取警告）。"""

    id: str
    filename: str
    kind: str
    mime: str
    size: int
    download_url: str
    text_length: int = 0
    extract_error: str = ""


class AttachmentLookupReq(BaseModel):
    """按当前会话查询已经上传且原件完整的附件。"""

    conversation_id: str = Field(min_length=1, max_length=36)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size: int = Field(gt=0)


class MessageResp(BaseModel):
    """面向前端渲染的可见历史问答消息项。

    usage 表示所属 Run 的累计 Usage（ModelGate RunUsage），仅填充
    message.id == run.assistant_message_id 的唯一最终助手消息；用户与中间消息为空。
    """

    id: int
    role: str
    content: list[dict[str, Any]]
    status: str
    events: list[dict[str, Any]] = Field(default_factory=list)
    # 所属 Run 累计 Usage，仅最终助手消息唯一填充一次；来自 ModelGate 查询而非本地持久化。
    usage: dict[str, Any] | None = None
    elapsed_ms: int = 0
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
