"""核心 SQLModel 数据库表定义。"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Column,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.mysql import LONGTEXT
from sqlmodel import Field, SQLModel

from app.core.database import UtcDateTime, utcnow

# SQLite 主键自增要求 INTEGER 类型，MySQL 侧保持 BIGINT。
_PK_BIGINT = BigInteger().with_variant(Integer, "sqlite")
# MySQL TEXT 仅 64 KB，助手正文、工具结果与思考过程都可能超过该上限；MySQL 用 LONGTEXT 保存完整文本。
_LONG_TEXT = Text().with_variant(LONGTEXT(), "mysql")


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
    selected_model: str = Field(
        default="", sa_column=Column(String(191), nullable=False, default="")
    )
    created_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(UtcDateTime(), nullable=False),
    )
    updated_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(UtcDateTime(), nullable=False),
    )


class LearnerProfile(SQLModel, table=True):
    """聊天自动生成的学习画像；首次生成前不存在记录。"""

    __tablename__ = "learner_profiles"

    user_id: str = Field(
        sa_column=Column(
            String(36),
            ForeignKey("users.id", ondelete="CASCADE"),
            primary_key=True,
        ),
    )
    data: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=Column(JSON, nullable=False),
    )
    last_synced_message_id: int = Field(
        default=0,
        sa_column=Column(_PK_BIGINT, nullable=False, default=0),
    )
    updated_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(UtcDateTime(), nullable=False),
    )


class Conversation(SQLModel, table=True):
    """聊天会话；历史内容与续跑上下文完全由消息表承载。"""

    __tablename__ = "conversations"
    __table_args__ = (Index("idx_conversations_user", "user_id", "updated_at"),)

    id: str = Field(
        default_factory=lambda: str(uuid.uuid4()),
        sa_column=Column(String(36), primary_key=True),
    )
    user_id: str = Field(sa_column=Column(String(36), nullable=False))
    title: str = Field(
        default="", sa_column=Column(String(200), nullable=False, default="")
    )
    # 当前会话最近一次上下文占用快照，供 GET /conversations/{id}/context 直接读取。
    context_snapshot: dict[str, Any] = Field(
        default_factory=dict, sa_column=Column(JSON, nullable=False),
    )
    created_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(UtcDateTime(), nullable=False),
    )
    updated_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(UtcDateTime(), nullable=False),
    )


class ConversationTurn(SQLModel, table=True):
    """会话轮次；仅在提交问题时创建，上传附件不创建轮次。"""

    __tablename__ = "turns"
    __table_args__ = (
        Index("idx_turns_user_conversation", "user_id", "conversation_id", "id"),
    )

    id: int | None = Field(
        default=None,
        sa_column=Column(_PK_BIGINT, primary_key=True, autoincrement=True),
    )
    user_id: str = Field(sa_column=Column(String(36), nullable=False, index=True))
    conversation_id: str = Field(
        sa_column=Column(
            String(36),
            ForeignKey("conversations.id", ondelete="CASCADE"),
            nullable=False,
        ),
    )
    created_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(UtcDateTime(), nullable=False),
    )


class Message(SQLModel, table=True):
    """对话事实记录：内容保持用户输入的原始有序块结构，按创建时间与行 ID 排序。"""

    __tablename__ = "messages"
    __table_args__ = (
        Index("idx_messages_history", "user_id", "conversation_id", "created_at", "id"),
        Index("idx_messages_run", "user_id", "run_id", "id"),
    )

    id: int | None = Field(
        default=None,
        sa_column=Column(_PK_BIGINT, primary_key=True, autoincrement=True),
    )
    user_id: str = Field(sa_column=Column(String(36), nullable=False, index=True))
    conversation_id: str = Field(
        sa_column=Column(
            String(36),
            ForeignKey("conversations.id", ondelete="CASCADE"),
            nullable=False,
        ),
    )
    turn_id: int = Field(
        sa_column=Column(
            _PK_BIGINT,
            ForeignKey("turns.id", ondelete="CASCADE"),
            nullable=False,
        ),
    )
    run_id: str = Field(default="", sa_column=Column(String(36), nullable=False, default=""))
    role: str = Field(sa_column=Column(String(16), nullable=False))
    # 有序内容块：text / image / file；图片与文件只引用 attachments.id，不存 Base64。
    content_blocks: list[dict[str, Any]] = Field(
        default_factory=list, sa_column=Column(JSON, nullable=False),
    )
    # 仅用于前端回看展示的助手思考过程，严禁回传至 LLM 历史上下文；长推理可能超过 64 KB。
    thinking: str = Field(default="", sa_column=Column(_LONG_TEXT, nullable=False, default=""))
    # 助手发起的工具调用参数（LangChain 规范 tool_calls），及工具结果对应的调用标识与名称。
    tool_calls: list[dict[str, Any]] = Field(
        default_factory=list, sa_column=Column(JSON, nullable=False),
    )
    tool_call_id: str = Field(default="", sa_column=Column(String(128), nullable=False))
    tool_name: str = Field(default="", sa_column=Column(String(128), nullable=False))
    status: str = Field(
        default="completed", sa_column=Column(String(16), nullable=False, default="completed")
    )
    created_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(UtcDateTime(), nullable=False),
    )


class AgentRun(SQLModel, table=True):
    """独立于连接的 Agent 执行尝试，绑定到所属轮次。"""

    __tablename__ = "agent_runs"
    __table_args__ = (
        Index("idx_agent_runs_user_turn", "user_id", "turn_id", "status"),
    )

    id: str = Field(
        default_factory=lambda: str(uuid.uuid4()),
        sa_column=Column(String(36), primary_key=True),
    )
    user_id: str = Field(sa_column=Column(String(36), nullable=False, index=True))
    conversation_id: str = Field(
        sa_column=Column(
            String(36),
            ForeignKey("conversations.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        )
    )
    turn_id: int = Field(
        sa_column=Column(
            _PK_BIGINT,
            ForeignKey("turns.id", ondelete="CASCADE"),
            nullable=False,
        ),
    )
    status: str = Field(
        default="queued", sa_column=Column(String(16), nullable=False, index=True, default="queued"),
    )
    action: str = Field(
        default="send", sa_column=Column(String(16), nullable=False, default="send"),
    )
    error: str = Field(default="", sa_column=Column(Text, nullable=False))
    error_code: str = Field(default="", sa_column=Column(String(32), nullable=False, default=""))
    # 运行开始时一次性估算的输入 Token 与模型响应 usage 的累计输出 Token。
    input_tokens: int = Field(default=0, sa_column=Column(Integer, nullable=False, default=0))
    output_tokens: int = Field(default=0, sa_column=Column(Integer, nullable=False, default=0))
    reasoning_tokens: int = Field(default=0, sa_column=Column(Integer, nullable=False, default=0))
    cached_tokens: int = Field(default=0, sa_column=Column(Integer, nullable=False, default=0))
    created_at: datetime = Field(default_factory=utcnow, sa_column=Column(UtcDateTime(), nullable=False))
    finished_at: datetime | None = Field(default=None, sa_column=Column(UtcDateTime()))


class Attachment(SQLModel, table=True):
    """会话内附件文件实体：按用户、会话与内容摘要唯一；出现位置由消息内容块引用。"""

    __tablename__ = "attachments"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "conversation_id", "sha256",
            name="uq_attachments_conversation_sha",
        ),
        Index("idx_attachments_conversation", "user_id", "conversation_id", "created_at"),
    )

    id: str = Field(
        default_factory=lambda: str(uuid.uuid4()),
        sa_column=Column(String(36), primary_key=True),
    )
    user_id: str = Field(sa_column=Column(String(36), nullable=False, index=True))
    conversation_id: str = Field(sa_column=Column(
        String(36), ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False,
    ))
    filename: str = Field(sa_column=Column(String(255), nullable=False))
    ext: str = Field(sa_column=Column(String(16), nullable=False))
    kind: str = Field(sa_column=Column(String(16), nullable=False))
    mime: str = Field(sa_column=Column(String(128), nullable=False))
    size: int = Field(default=0, sa_column=Column(BigInteger, nullable=False, default=0))
    sha256: str = Field(sa_column=Column(String(64), nullable=False))
    stored_path: str = Field(sa_column=Column(String(255), nullable=False))
    extracted_path: str = Field(default="", sa_column=Column(String(255), nullable=False))
    text_length: int = Field(default=0, sa_column=Column(Integer, nullable=False))
    extract_error: str = Field(default="", sa_column=Column(Text, nullable=False))
    created_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(UtcDateTime(), nullable=False),
    )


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
    created_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(UtcDateTime(), nullable=False),
    )
    updated_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(UtcDateTime(), nullable=False),
    )


class KnowledgeDocument(SQLModel, table=True):
    """个人知识库中的已入库文档元数据与向量索引状态。"""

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
