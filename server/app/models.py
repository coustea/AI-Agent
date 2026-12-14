"""核心 SQLModel 数据库表定义。"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Column,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
)
from sqlmodel import Field, SQLModel

from app.core.database import UtcDateTime, utcnow

# SQLite 主键自增要求 INTEGER 类型，MySQL 侧保持 BIGINT。
_PK_BIGINT = BigInteger().with_variant(Integer, "sqlite")


class User(SQLModel, table=True):
    """用户表，对齐 Mentorly 的 UUID 主键与邮箱登录契约。"""

    __tablename__ = "users"
    __table_args__ = (
        Index("idx_users_username", "username"),
        Index("idx_users_status", "status"),
    )

    id: str = Field(
        default_factory=lambda: str(uuid.uuid4()),
        sa_column=Column(String(36), primary_key=True),
    )
    email: str = Field(sa_column=Column(String(191), nullable=False, unique=True))
    username: str = Field(sa_column=Column(String(100), nullable=False))
    password_hash: str = Field(sa_column=Column(String(255), nullable=False))
    status: int = Field(default=1, sa_column=Column(SmallInteger, nullable=False, default=1))
    created_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(UtcDateTime(), nullable=False),
    )
    updated_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(UtcDateTime(), nullable=False),
    )


class LearnerProfile(SQLModel, table=True):
    """学习者画像与长期记忆表，与每用户 /memory/AGENTS.md 双向同步。"""

    __tablename__ = "learner_profiles"

    user_id: str = Field(
        sa_column=Column(
            String(36),
            ForeignKey("users.id", ondelete="CASCADE"),
            primary_key=True,
        ),
    )
    background: str = Field(default="", sa_column=Column(String(200), nullable=False, default=""))
    learning_goal: str = Field(default="", sa_column=Column(Text, nullable=False, default=""))
    proficiency_level: str = Field(
        default="intermediate",
        sa_column=Column(String(32), nullable=False, default="intermediate"),
    )
    learning_style: str = Field(
        default="example_driven",
        sa_column=Column(String(32), nullable=False, default="example_driven"),
    )
    preferred_languages: list[str] = Field(
        default_factory=list,
        sa_column=Column(JSON, nullable=False),
    )
    weak_points: list[str] = Field(
        default_factory=list,
        sa_column=Column(JSON, nullable=False),
    )
    memory_notes: str = Field(default="", sa_column=Column(Text, nullable=False, default=""))
    updated_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(UtcDateTime(), nullable=False),
    )


class Conversation(SQLModel, table=True):
    """聊天会话表，保存持有人及下一轮唯一的有效上下文快照。"""

    __tablename__ = "conversations"
    __table_args__ = (Index("idx_conversations_user", "user_id", "updated_at", "deleted_at"),)

    id: str = Field(
        default_factory=lambda: str(uuid.uuid4()),
        sa_column=Column(String(36), primary_key=True),
    )
    user_id: str = Field(sa_column=Column(String(36), nullable=False))
    title: str = Field(
        default="新会话", sa_column=Column(String(200), nullable=False, default="新会话")
    )
    context_messages: list[dict[str, Any]] = Field(
        default_factory=list,
        sa_column=Column(JSON, nullable=False),
    )
    input_context: list[dict[str, Any]] | None = Field(
        default=None, sa_column=Column(JSON, nullable=True),
    )
    context_tokens: int = Field(
        default=0,
        sa_column=Column(Integer, nullable=False, default=0),
    )
    context_breakdown: dict[str, int] | None = Field(
        default=None,
        sa_column=Column(JSON, nullable=True),
    )
    created_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(UtcDateTime(), nullable=False),
    )
    updated_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(UtcDateTime(), nullable=False),
    )
    deleted_at: datetime | None = Field(
        default=None,
        sa_column=Column(UtcDateTime(), nullable=True),
    )


class Message(SQLModel, table=True):
    """可见问答消息；内容块只保存文字和附件引用。"""

    __tablename__ = "messages"
    __table_args__ = (Index("idx_messages_conversation", "conversation_id", "id"),)

    id: int | None = Field(
        default=None,
        sa_column=Column(_PK_BIGINT, primary_key=True, autoincrement=True),
    )
    conversation_id: str = Field(
        sa_column=Column(
            String(36),
            ForeignKey("conversations.id", ondelete="CASCADE"),
            nullable=False,
        ),
    )
    role: str = Field(sa_column=Column(String(16), nullable=False))
    content: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    status: str = Field(
        default="completed", sa_column=Column(String(16), nullable=False, default="completed")
    )
    tokens: int = Field(default=0, sa_column=Column(Integer, nullable=False, default=0))
    created_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(UtcDateTime(), nullable=False),
    )


class AgentRun(SQLModel, table=True):
    """独立于连接的 Agent 轮次；active_key 保证每个会话最多一个活动任务。"""

    __tablename__ = "agent_runs"
    id: str = Field(default_factory=lambda: str(uuid.uuid4()), primary_key=True, max_length=36)
    user_id: str = Field(max_length=36)
    conversation_id: str = Field(max_length=36, index=True)
    user_message_id: int | None = Field(default=None, sa_column=Column(
        _PK_BIGINT, ForeignKey("messages.id", ondelete="SET NULL"), nullable=True,
    ))
    assistant_message_id: int | None = Field(default=None, sa_column=Column(
        _PK_BIGINT, ForeignKey("messages.id", ondelete="SET NULL"), nullable=True, index=True,
    ))
    active_key: str | None = Field(default=None, max_length=36, unique=True)
    status: str = Field(default="queued", max_length=16, index=True)
    action: str = Field(default="send", max_length=16)
    enable_thinking: bool = Field(
        default=False,
        sa_column=Column(Boolean, nullable=False, default=False),
    )
    error: str = Field(default="", sa_column=Column(Text, nullable=False))
    usage: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    elapsed_ms: int = Field(default=0, sa_column=Column(Integer, nullable=False))
    thinking_ms: int = Field(default=0, sa_column=Column(Integer, nullable=False))
    created_at: datetime = Field(default_factory=utcnow, sa_column=Column(UtcDateTime(), nullable=False))
    finished_at: datetime | None = Field(default=None, sa_column=Column(UtcDateTime()))


class RunEvent(SQLModel, table=True):
    """按递增游标保存事件，连接恢复时仅补发尚未消费的内容。"""

    __tablename__ = "run_events"
    __table_args__ = (Index("idx_run_events_cursor", "run_id", "id"),)
    id: int | None = Field(default=None, sa_column=Column(_PK_BIGINT, primary_key=True, autoincrement=True))
    run_id: str = Field(max_length=36)
    name: str = Field(max_length=32)
    data: dict[str, Any] = Field(sa_column=Column(JSON, nullable=False))


class Attachment(SQLModel, table=True):
    """附件元数据；原件和提取全文均只保存会话内相对路径。"""

    __tablename__ = "attachments"
    __table_args__ = (
        Index("idx_attachments_conversation", "conversation_id"),
        UniqueConstraint("conversation_id", "sha256", name="uq_attachments_content"),
    )

    id: str = Field(
        default_factory=lambda: str(uuid.uuid4()),
        sa_column=Column(String(36), primary_key=True),
    )
    conversation_id: str = Field(sa_column=Column(
        String(36), ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False,
    ))
    filename: str = Field(sa_column=Column(String(255), nullable=False))
    ext: str = Field(sa_column=Column(String(16), nullable=False))
    kind: str = Field(sa_column=Column(String(16), nullable=False))
    mime: str = Field(sa_column=Column(String(128), nullable=False))
    size: int = Field(default=0, sa_column=Column(BigInteger, nullable=False, default=0))
    sha256: str = Field(sa_column=Column(String(64), nullable=False))
    stored: str = Field(sa_column=Column(String(255), nullable=False))
    extracted_path: str = Field(default="", sa_column=Column(String(255), nullable=False))
    text_length: int = Field(default=0, sa_column=Column(Integer, nullable=False))
    extract_error: str = Field(default="", sa_column=Column(Text, nullable=False))
    created_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(UtcDateTime(), nullable=False),
    )


class MessageAttachment(SQLModel, table=True):
    """用户消息中附件发送位置的不可变索引投影，与 messages.content 在同一事务写入。"""

    __tablename__ = "message_attachments"
    __table_args__ = (
        UniqueConstraint("message_id", "block_index", name="uq_message_attachments_block"),
        Index("idx_msg_att_conv_msg", "conversation_id", "message_id", "block_index"),
        Index("idx_msg_att_conv_att", "conversation_id", "attachment_id", "message_id"),
        Index("idx_msg_att_conv_send", "conversation_id", "send_seq"),
        Index("idx_msg_att_conv_kind", "conversation_id", "attachment_kind", "kind_seq"),
    )

    id: int | None = Field(
        default=None,
        sa_column=Column(_PK_BIGINT, primary_key=True, autoincrement=True),
    )
    conversation_id: str = Field(
        sa_column=Column(
            String(36),
            ForeignKey("conversations.id", ondelete="CASCADE"),
            nullable=False,
        ),
    )
    message_id: int = Field(
        sa_column=Column(
            _PK_BIGINT,
            ForeignKey("messages.id", ondelete="CASCADE"),
            nullable=False,
        ),
    )
    message_index: int = Field(sa_column=Column(Integer, nullable=False))
    block_index: int = Field(sa_column=Column(Integer, nullable=False))
    send_seq: int = Field(sa_column=Column(Integer, nullable=False))
    kind_seq: int = Field(sa_column=Column(Integer, nullable=False))
    attachment_id: str = Field(
        sa_column=Column(
            String(36),
            ForeignKey("attachments.id", ondelete="CASCADE"),
            nullable=False,
        ),
    )
    attachment_kind: str = Field(sa_column=Column(String(16), nullable=False))
    message_excerpt: str = Field(default="", sa_column=Column(String(200), nullable=False, default=""))
    created_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(UtcDateTime(), nullable=False),
    )


class AttachmentAnalysis(SQLModel, table=True):
    """一次独立的附件分析分组；通过 attachment_analysis_items 精确关联涉及的一或多个附件。"""

    __tablename__ = "attachment_analyses"
    __table_args__ = (
        Index("idx_attachment_analyses_conv_answer", "conversation_id", "assistant_message_id", "id"),
        Index("idx_attachment_analyses_run", "run_id"),
    )

    id: int | None = Field(
        default=None,
        sa_column=Column(_PK_BIGINT, primary_key=True, autoincrement=True),
    )
    conversation_id: str = Field(
        sa_column=Column(
            String(36),
            ForeignKey("conversations.id", ondelete="CASCADE"),
            nullable=False,
        ),
    )
    user_message_id: int = Field(
        sa_column=Column(
            _PK_BIGINT,
            ForeignKey("messages.id", ondelete="CASCADE"),
            nullable=False,
        ),
    )
    assistant_message_id: int = Field(
        sa_column=Column(
            _PK_BIGINT,
            ForeignKey("messages.id", ondelete="CASCADE"),
            nullable=False,
        ),
    )
    run_id: str = Field(
        sa_column=Column(
            String(36),
            ForeignKey("agent_runs.id", ondelete="CASCADE"),
            nullable=False,
        ),
    )
    source: str = Field(sa_column=Column(String(32), nullable=False))
    agent: str = Field(default="tutor", sa_column=Column(String(32), nullable=False, default="tutor"))
    scope: str = Field(default="single", sa_column=Column(String(16), nullable=False, default="single"))
    prompt: str = Field(default="", sa_column=Column(Text, nullable=False, default=""))
    result_text: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    created_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(UtcDateTime(), nullable=False),
    )


class AttachmentAnalysisItem(SQLModel, table=True):
    """单次分析分组内的有序附件关联，隔离同轮回答中的多组独立分析。"""

    __tablename__ = "attachment_analysis_items"
    __table_args__ = (
        Index("idx_analysis_items_att", "attachment_id", "analysis_id"),
    )

    analysis_id: int = Field(
        sa_column=Column(
            _PK_BIGINT,
            ForeignKey("attachment_analyses.id", ondelete="CASCADE"),
            primary_key=True,
        ),
    )
    attachment_id: str = Field(
        sa_column=Column(
            String(36),
            ForeignKey("attachments.id", ondelete="CASCADE"),
            primary_key=True,
        ),
    )
    position: int = Field(default=1, sa_column=Column(Integer, nullable=False, default=1))


class KnowledgeCollection(SQLModel, table=True):
    """用户个人知识库集合（按课程/专题组织，跨会话持久化复用）。"""

    __tablename__ = "knowledge_collections"
    __table_args__ = (
        Index("idx_kb_collections_user", "user_id", "updated_at"),
    )

    id: str = Field(
        default_factory=lambda: str(uuid.uuid4()),
        sa_column=Column(String(36), primary_key=True),
    )
    user_id: str = Field(
        sa_column=Column(
            String(36),
            ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
    )
    name: str = Field(sa_column=Column(String(120), nullable=False))
    description: str = Field(default="", sa_column=Column(String(500), nullable=False, default=""))
    doc_count: int = Field(default=0, sa_column=Column(Integer, nullable=False, default=0))
    total_bytes: int = Field(default=0, sa_column=Column(BigInteger, nullable=False, default=0))
    created_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(UtcDateTime(), nullable=False),
    )
    updated_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(UtcDateTime(), nullable=False),
    )


class KnowledgeDocument(SQLModel, table=True):
    """个人知识库中的已入库文档元数据与混合索引状态。"""

    __tablename__ = "knowledge_documents"
    __table_args__ = (
        UniqueConstraint("collection_id", "sha256", name="uq_kb_doc_content"),
        Index("idx_kb_docs_user_col", "user_id", "collection_id", "created_at"),
    )

    id: str = Field(
        default_factory=lambda: str(uuid.uuid4()),
        sa_column=Column(String(36), primary_key=True),
    )
    collection_id: str = Field(
        sa_column=Column(
            String(36),
            ForeignKey("knowledge_collections.id", ondelete="CASCADE"),
            nullable=False,
        ),
    )
    user_id: str = Field(
        sa_column=Column(
            String(36),
            ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
    )
    filename: str = Field(sa_column=Column(String(255), nullable=False))
    ext: str = Field(sa_column=Column(String(16), nullable=False))
    size: int = Field(default=0, sa_column=Column(BigInteger, nullable=False, default=0))
    sha256: str = Field(sa_column=Column(String(64), nullable=False))
    stored_path: str = Field(sa_column=Column(String(255), nullable=False))
    extracted_path: str = Field(default="", sa_column=Column(String(255), nullable=False, default=""))
    chunk_count: int = Field(default=0, sa_column=Column(Integer, nullable=False, default=0))
    status: str = Field(default="indexing", sa_column=Column(String(16), nullable=False, default="indexing"))
    error: str = Field(default="", sa_column=Column(Text, nullable=False, default=""))
    created_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(UtcDateTime(), nullable=False),
    )
    updated_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(UtcDateTime(), nullable=False),
    )


class UserDailyUsage(SQLModel, table=True):
    """按用户与 UTC 日期聚合的 Token 与运行次数配额账本。"""

    __tablename__ = "user_daily_usage"
    __table_args__ = (
        UniqueConstraint("user_id", "usage_date", name="uq_user_daily_usage"),
    )

    id: int | None = Field(
        default=None,
        sa_column=Column(_PK_BIGINT, primary_key=True, autoincrement=True),
    )
    user_id: str = Field(
        sa_column=Column(
            String(36),
            ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
    )
    usage_date: str = Field(sa_column=Column(String(10), nullable=False))
    run_count: int = Field(default=0, sa_column=Column(Integer, nullable=False, default=0))
    total_tokens: int = Field(default=0, sa_column=Column(BigInteger, nullable=False, default=0))
    cached_tokens: int = Field(default=0, sa_column=Column(BigInteger, nullable=False, default=0))
    updated_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(UtcDateTime(), nullable=False),
    )
