"""会话、消息、附件和运行的 HTTP 数据契约。"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

# 前端与后端共享的唯一规范思考模式；旧伪档位和任意字符串不再接受。
ReasoningMode = Literal["off", "low", "high", "max"]


class RenameConversationReq(BaseModel):
    """重命名会话请求参数。"""

    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class TextContent(BaseModel):
    """用户输入的原始文字。"""

    type: Literal["text"]
    text: str


class AttachmentContent(BaseModel):
    """已上传图片或文件的引用，不接收图片二进制。"""

    type: Literal["image", "file"]
    attachment_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]


class RunOptions(BaseModel):
    """每轮运行必须显式上传规范思考模式；拒绝旧选项与任意扩展字段。"""

    model_config = ConfigDict(extra="forbid")

    reasoning: ReasoningMode


class SendRunReq(RunOptions):
    """发送有序的文字、图片或文件内容块。"""

    action: Literal["send"]
    content: list[TextContent | AttachmentContent] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def _require_effective_content(self) -> "SendRunReq":
        """拒绝没有任何有效文本或附件引用的空内容消息。"""
        if not any(
            isinstance(block, AttachmentContent) or (isinstance(block, TextContent) and block.text.strip())
            for block in self.content
        ):
            raise ValueError("消息内容不能为空")
        return self


class RegenerateRunReq(RunOptions):
    """删除目标轮回答并以同一提问重新运行。"""

    action: Literal["regenerate"]
    turn_id: int


class ResumeRunReq(RunOptions):
    """从数据库中未完成的工具调用链继续目标轮运行。"""

    action: Literal["resume"]
    turn_id: int


StartRunReq = Annotated[SendRunReq | RegenerateRunReq | ResumeRunReq, Field(discriminator="action")]


class ActiveRunBrief(BaseModel):
    """会话列表内展示的活跃运行摘要。"""

    id: str
    turn_id: int
    status: str
    action: str
    created_at: datetime


class RunResp(BaseModel):
    """对外暴露的运行状态与运行 Token 统计。"""

    id: str
    conversation_id: str
    turn_id: int
    status: str
    action: str
    error: str = ""
    error_code: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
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


class ContentBlockResp(BaseModel):
    """消息内容块；图片/文件块内联对应的附件元数据。"""

    type: Literal["text", "image", "file"]
    text: str = ""
    attachment_id: str = ""
    attachment: AttachmentResp | None = None


class AttachmentLookupReq(BaseModel):
    """按当前会话查询已上传的相同内容附件。"""

    conversation_id: str
    sha256: str


class MessageResp(BaseModel):
    """历史对话事实记录，直接对应 messages 表中的一行与有序内容块。"""

    id: int
    turn_id: int
    role: Literal["user", "assistant", "tool"]
    content_blocks: list[ContentBlockResp] = Field(default_factory=list)
    thinking: str = ""
    tool_calls: list[dict[str, Any]] = Field(default_factory=list)
    tool_call_id: str = ""
    tool_name: str = ""
    status: str
    run_id: str = ""
    run_error: str = ""
    run_error_code: str = ""
    created_at: datetime


class OutputFileResp(BaseModel):
    """会话 output 目录内可下载产物的元数据。"""

    name: str
    size: int
    modified_at: datetime
    download_url: str


class ContextBreakdownItem(BaseModel):
    """单类输入内容的 Token 估算数量。"""

    type: str
    tokens: int


class ConversationContextResp(BaseModel):
    """当前会话在当前所选模型下的上下文占用快照。"""

    model: str
    phase: Literal["estimate", "usage"]
    estimated: bool
    input_tokens: int
    output_tokens: int
    input_budget: int
    context_window: int
    overflow: bool = False
    breakdown: list[ContextBreakdownItem] = Field(default_factory=list)
