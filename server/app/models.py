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
from sqlalchemy.dialects import mysql
from sqlmodel import Field, SQLModel

from app.db import UtcDateTime, utcnow

# SQLite 主键自增要求 INTEGER 类型，MySQL 侧保持 BIGINT。
_PK_BIGINT = BigInteger().with_variant(Integer, "sqlite")
_LONGTEXT = Text().with_variant(mysql.LONGTEXT(), "mysql")
_MEDIUMTEXT = Text().with_variant(mysql.MEDIUMTEXT(), "mysql")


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
    context_messages: list[dict[str, Any]] | None = Field(
        default_factory=list,
        sa_column=Column(JSON, nullable=True),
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
    """聊天消息表；visible 区分面向用户的问答与内部工具调用轨迹。"""

    __tablename__ = "messages"
    __table_args__ = (Index("idx_messages_conv_vis", "conversation_id", "visible", "created_at"),)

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
    visible: bool = Field(default=True, sa_column=Column(Boolean, nullable=False, default=True))
    role: str = Field(sa_column=Column(String(16), nullable=False))
    content: str = Field(default="", sa_column=Column(_LONGTEXT, nullable=False))
    status: str = Field(
        default="completed", sa_column=Column(String(16), nullable=False, default="completed")
    )
    tokens: int = Field(default=0, sa_column=Column(Integer, nullable=False, default=0))
    attachment_ids: list[str] | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    input_context: list[dict[str, Any]] | None = Field(
        default=None,
        sa_column=Column(JSON, nullable=True),
    )
    model_message: dict[str, Any] | None = Field(
        default=None, sa_column=Column(JSON, nullable=True)
    )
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
    active_key: str | None = Field(default=None, max_length=36, unique=True)
    status: str = Field(default="queued", max_length=16, index=True)
    error: str = Field(default="", sa_column=Column(Text, nullable=False))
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


class CommandExecution(SQLModel, table=True):
    """通用命令执行记录，完整输出存放在所属工作区。"""

    __tablename__ = "command_executions"
    id: str = Field(primary_key=True, max_length=36)
    run_id: str = Field(max_length=36, index=True)
    command: str = Field(sa_column=Column(Text, nullable=False))
    status: str = Field(default="running", max_length=16)
    exit_code: int | None = None
    elapsed_ms: int = 0
    created_at: datetime = Field(default_factory=utcnow, sa_column=Column(UtcDateTime(), nullable=False))


class Attachment(SQLModel, table=True):
    """聊天附件表，统一承载文档附件与图片附件的元数据与提取文本/视觉索引。"""

    __tablename__ = "attachments"
    __table_args__ = (
        Index("idx_attachments_user", "user_id", "created_at"),
        Index("idx_attachments_conversation", "conversation_id"),
        UniqueConstraint("user_id", "conversation_id", "sha256", name="uq_attachments_content"),
    )

    id: str = Field(
        default_factory=lambda: str(uuid.uuid4()),
        sa_column=Column(String(36), primary_key=True),
    )
    user_id: str = Field(sa_column=Column(String(36), nullable=False))
    conversation_id: str = Field(sa_column=Column(String(36), nullable=False))
    filename: str = Field(sa_column=Column(String(255), nullable=False))
    ext: str = Field(sa_column=Column(String(16), nullable=False))
    kind: str = Field(sa_column=Column(String(16), nullable=False))
    mime: str = Field(sa_column=Column(String(128), nullable=False))
    size: int = Field(default=0, sa_column=Column(BigInteger, nullable=False, default=0))
    sha256: str = Field(sa_column=Column(String(64), nullable=False))
    stored: str = Field(sa_column=Column(String(255), nullable=False))
    width: int | None = Field(default=None, sa_column=Column(Integer, nullable=True))
    height: int | None = Field(default=None, sa_column=Column(Integer, nullable=True))
    text: str = Field(default="", sa_column=Column(_MEDIUMTEXT, nullable=False))
    extract_error: str = Field(default="", sa_column=Column(Text, nullable=False))
    created_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(UtcDateTime(), nullable=False),
    )
