"""个人知识库集合、文档入库与即时向量检索 HTTP 路由。"""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, File, UploadFile
from fastapi.responses import JSONResponse

from app.api.deps import CurrentUser, DbSession
from app.api.response import ok
from app.config import config
from app.schemas.knowledge import (
    CreateKnowledgeCollectionReq,
    KnowledgeCollectionResp,
    KnowledgeDocumentResp,
    KnowledgeSearchHitResp,
    KnowledgeSearchReq,
)
from app.rag import service as rag_service, store

router = APIRouter()


@router.get("/knowledge-bases")
async def list_knowledge_bases(
    identity: CurrentUser,
    session: DbSession,
) -> JSONResponse:
    """列出当前用户的个人知识库集合与文档统计。"""
    overview = await rag_service.get_overview(session, identity.user_id)
    return ok(overview)


@router.post("/knowledge-bases")
async def create_knowledge_base(
    payload: CreateKnowledgeCollectionReq,
    identity: CurrentUser,
    session: DbSession,
) -> JSONResponse:
    """创建新的个人知识库集合。"""
    collection = await rag_service.create_collection(
        session, identity.user_id, payload.name, payload.description,
    )
    return ok(KnowledgeCollectionResp(
        id=collection.id,
        name=collection.name,
        description=collection.description,
        doc_count=0,
        total_bytes=0,
        created_at=collection.created_at,
        updated_at=collection.updated_at,
    ))


@router.delete("/knowledge-bases/{collection_id}")
async def delete_knowledge_base(
    collection_id: str,
    identity: CurrentUser,
    session: DbSession,
) -> JSONResponse:
    """删除个人知识库集合及其全部文档与向量索引。"""
    await rag_service.delete_collection(session, identity.user_id, collection_id)
    return ok({"ok": True})


@router.get("/knowledge-bases/{collection_id}/documents")
async def list_knowledge_documents(
    collection_id: str,
    identity: CurrentUser,
    session: DbSession,
) -> JSONResponse:
    """列出指定个人知识库集合内的全部文档。"""
    docs = await rag_service.list_documents(session, identity.user_id, collection_id)
    return ok([KnowledgeDocumentResp.model_validate(doc) for doc in docs])


@router.post("/knowledge-bases/{collection_id}/documents")
async def upload_knowledge_document(
    collection_id: str,
    identity: CurrentUser,
    session: DbSession,
    file: UploadFile = File(...),
) -> JSONResponse:
    """上传文档至个人知识库并构建向量索引。"""
    data = await file.read(config.settings.chat.max_attachment_bytes + 1)
    doc = await rag_service.upload_document(
        session,
        user_id=identity.user_id,
        collection_id=collection_id,
        filename=file.filename or "document",
        data=data,
    )
    return ok(KnowledgeDocumentResp.model_validate(doc))


@router.delete("/knowledge-bases/{collection_id}/documents/{document_id}")
async def delete_knowledge_document(
    collection_id: str,
    document_id: str,
    identity: CurrentUser,
    session: DbSession,
) -> JSONResponse:
    """删除指定个人知识库文档并清理对应索引分块。"""
    await rag_service.delete_document(session, identity.user_id, collection_id, document_id)
    return ok({"ok": True})


@router.post("/knowledge-bases/search")
async def search_knowledge_bases(
    payload: KnowledgeSearchReq,
    identity: CurrentUser,
) -> JSONResponse:
    """在当前用户个人知识库中即时预览向量检索结果。"""
    hits = await asyncio.to_thread(
        store.search,
        payload.query,
        scope="personal",
        user_id=identity.user_id,
        collection_id=payload.collection_id,
        limit=payload.limit,
    )
    return ok([KnowledgeSearchHitResp.model_validate(hit) for hit in hits])
