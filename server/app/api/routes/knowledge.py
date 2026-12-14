"""个人知识库集合、文档入库与即时混合检索 HTTP 路由。"""

from __future__ import annotations

from fastapi import APIRouter, File, Form, UploadFile
from fastapi.responses import JSONResponse

from app.api.deps import CurrentUser, DbSession, RunServiceDep
from app.api.response import fail, ok
from app.schemas.knowledge import (
    CreateKnowledgeCollectionReq,
    KnowledgeCollectionResp,
    KnowledgeDocumentResp,
    KnowledgeOverviewResp,
    KnowledgeSearchHitResp,
    KnowledgeSearchReq,
)
from app.services import knowledge as knowledge_service

router = APIRouter()


@router.get("/knowledge-bases")
async def list_knowledge_bases(
    identity: CurrentUser,
    session: DbSession,
    runs: RunServiceDep,
) -> JSONResponse:
    """列出当前用户的个人知识库集合与容量配额。"""
    collections = await knowledge_service.list_collections(session, identity.user_id)
    total_docs, total_bytes = await knowledge_service.get_user_kb_usage(session, identity.user_id)
    overview = KnowledgeOverviewResp(
        collections=[KnowledgeCollectionResp.model_validate(item) for item in collections],
        total_docs=total_docs,
        total_bytes=total_bytes,
        max_docs=runs.cfg.security.max_kb_docs_per_user,
        max_bytes=runs.cfg.security.max_kb_bytes_per_user,
    )
    return ok(overview)


@router.post("/knowledge-bases")
async def create_knowledge_base(
    payload: CreateKnowledgeCollectionReq,
    identity: CurrentUser,
    session: DbSession,
) -> JSONResponse:
    """创建新的个人知识库集合。"""
    try:
        collection = await knowledge_service.create_collection(
            session, identity.user_id, payload.name, payload.description,
        )
    except ValueError as exc:
        return fail(400, str(exc))
    return ok(KnowledgeCollectionResp.model_validate(collection))


@router.delete("/knowledge-bases/{collection_id}")
async def delete_knowledge_base(
    collection_id: str,
    identity: CurrentUser,
    session: DbSession,
    runs: RunServiceDep,
) -> JSONResponse:
    """删除个人知识库集合及其全部文档与混合索引。"""
    await knowledge_service.delete_collection(
        session, identity.user_id, collection_id, cfg=runs.cfg,
    )
    return ok({"ok": True})


@router.get("/knowledge-bases/{collection_id}/documents")
async def list_knowledge_documents(
    collection_id: str,
    identity: CurrentUser,
    session: DbSession,
) -> JSONResponse:
    """列出指定个人知识库集合内的全部文档。"""
    docs = await knowledge_service.list_documents(session, identity.user_id, collection_id)
    return ok([KnowledgeDocumentResp.model_validate(doc) for doc in docs])


@router.post("/knowledge-bases/{collection_id}/documents")
async def upload_knowledge_document(
    collection_id: str,
    identity: CurrentUser,
    session: DbSession,
    runs: RunServiceDep,
    file: UploadFile = File(...),
    sha256: str = Form(default=""),
) -> JSONResponse:
    """上传文档至个人知识库并构建 FTS5 / 向量混合索引。"""
    data = await file.read(runs.cfg.chat.max_attachment_bytes + 1)
    doc = await knowledge_service.upload_document(
        session,
        user_id=identity.user_id,
        collection_id=collection_id,
        filename=file.filename or "document",
        data=data,
        sha256=sha256,
        cfg=runs.cfg,
    )
    return ok(KnowledgeDocumentResp.model_validate(doc))


@router.delete("/knowledge-bases/{collection_id}/documents/{document_id}")
async def delete_knowledge_document(
    collection_id: str,
    document_id: str,
    identity: CurrentUser,
    session: DbSession,
    runs: RunServiceDep,
) -> JSONResponse:
    """删除指定个人知识库文档并清理对应索引分块。"""
    await knowledge_service.delete_document(
        session, identity.user_id, collection_id, document_id, cfg=runs.cfg,
    )
    return ok({"ok": True})


@router.post("/knowledge-bases/search")
async def search_knowledge_bases(
    payload: KnowledgeSearchReq,
    identity: CurrentUser,
    runs: RunServiceDep,
) -> JSONResponse:
    """在当前用户个人知识库中即时预览混合检索结果。"""
    hits = await knowledge_service.search_personal_knowledge(
        user_id=identity.user_id,
        query=payload.query,
        collection_id=payload.collection_id,
        limit=payload.limit,
        cfg=runs.cfg,
    )
    return ok([KnowledgeSearchHitResp.model_validate(hit) for hit in hits])
