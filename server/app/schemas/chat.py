"""会话、消息、附件和运行的 HTTP 数据契约。"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field


class RenameConversationReq(BaseModel):
    """重命名会话请求参数。"""

    title: str


class TextContent(BaseModel):
    """用户输入的原始文字。"""

    type: Literal["text"]
    text: str


class AttachmentContent(BaseModel):
    """已上传图片或文件的引用，不接收图片二进制。"""

    type: Literal["image", "file"]
    attachment_id: str


class RunOptions(BaseModel):
    """每轮运行显式上传统一的思考模式，不再透传任意厂商参数。"""

    reasoning: str = "off"


class SendRunReq(RunOptions):
    """发送有序的文字、图片或文件内容块。"""

    action: Literal["send"]
    content: list[TextContent | AttachmentContent]


class RegenerateRunReq(RunOptions):
    """删除最后一轮回答并以同一提问重新运行。"""

    action: Literal["regenerate"]


class ResumeRunReq(RunOptions):
    """从数据库中未完成的工具调用链继续最后一轮运行。"""

    action: Literal["resume"]


StartRunReq = Annotated[SendRunReq | RegenerateRunReq | ResumeRunReq, Field(discriminator="action")]


class ActiveRunBrief(BaseModel):
    """会话列表内展示的活跃运行摘要。"""

    id: str
    status: str
    action: str
    created_at: datetime


class RunResp(BaseModel):
    """对外暴露的运行状态；不承载已移除的本地用量快照。"""

    id: str
    conversation_id: str
    status: str
    action: str
    error: str = ""
    created_at: datetime
    finished_at: datetime | None = None


class ConversationResp(BaseModel):
    """会话列表项及创建成功响应。"""

    id: str
    title: str
    active_run: ActiveRunBrief | None = None
    created_at: datetime
    updated_at: datetime


class AttachmentResp(BaseModel):
    """附件上传、下载与消息内联展示共用的元数据。"""

    id: str
    filename: str
    kind: str
    mime: str
    size: int
    download_url: str
    text_length: int = 0
    extract_error: str = ""


class AttachmentRefResp(BaseModel):
    """用户消息中按发送顺序保留的附件引用。"""

    block_index: int
    text_offset: int = 0
    attachment: AttachmentResp


class AttachmentLookupReq(BaseModel):
    """按当前会话查询已上传的相同内容附件。"""

    conversation_id: str
    sha256: str


class MessageResp(BaseModel):
    """历史对话事实记录，直接对应 messages 表中的一行。"""

    id: int
    role: Literal["user", "assistant", "tool"]
    content: str
    attachments: list[AttachmentRefResp] = Field(default_factory=list)
    tool_calls: list[dict[str, Any]] = Field(default_factory=list)
    tool_call_id: str = ""
    tool_name: str = ""
    status: str
    run_id: str = ""
    created_at: datetime


class OutputFileResp(BaseModel):
    """会话 output 目录内可下载产物的元数据。"""

    name: str
    size: int
    modified_at: datetime
    download_url: str
