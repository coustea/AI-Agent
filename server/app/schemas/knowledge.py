"""个人知识库集合、文档与检索响应 DTO 定义。"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


class CreateKnowledgeCollectionReq(BaseModel):
    """创建个人知识库集合请求体。"""

    name: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=500)


class KnowledgeCollectionResp(BaseModel):
    """个人知识库集合响应 DTO。"""

    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    description: str
    doc_count: int
    total_bytes: int
    created_at: datetime
    updated_at: datetime


class KnowledgeOverviewResp(BaseModel):
    """个人知识库列表及容量配额概览 DTO。"""

    collections: list[KnowledgeCollectionResp]
    total_docs: int
    total_bytes: int
    max_docs: int
    max_bytes: int


class KnowledgeDocumentResp(BaseModel):
    """个人知识库单篇文档状态与元数据 DTO。"""

    model_config = ConfigDict(from_attributes=True)

    id: str
    collection_id: str
    filename: str
    ext: str
    size: int
    chunk_count: int
    status: str
    error: str
    created_at: datetime
    updated_at: datetime


class KnowledgeSearchReq(BaseModel):
    """个人知识库即时检索请求体。"""

    query: str = Field(min_length=1, max_length=200)
    collection_id: str = Field(default="", max_length=36)
    limit: int = Field(default=5, ge=1, le=10)


class KnowledgeSearchHitResp(BaseModel):
    """个人知识库检索命中片段 DTO。"""

    model_config = ConfigDict(from_attributes=True)

    collection_id: str
    collection_name: str
    document_id: str
    filename: str
    heading: str
    body: str
    score: float
