"""个人知识库集合、文档与检索响应 DTO 定义。"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, StringConstraints


class CreateKnowledgeCollectionReq(BaseModel):
    """创建个人知识库集合请求体。"""

    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
    description: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] = ""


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
    """个人知识库列表与文档统计概览 DTO。"""

    collections: list[KnowledgeCollectionResp]
    total_docs: int
    total_bytes: int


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

    query: str
    collection_id: str = ""
    limit: int = 5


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
