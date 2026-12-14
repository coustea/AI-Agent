"""个人知识库集合与文档管理、配额校验、混合索引构建及跨会话检索服务。"""

from __future__ import annotations

import asyncio
import hashlib
import shutil
from pathlib import Path

from loguru import logger
from sqlalchemy import func
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.config import AppSettings, settings
from app.core.database import utcnow
from app.core.logger import error_reason
from app.models import KnowledgeCollection, KnowledgeDocument
from app.services.quota import QuotaExceededError
from app.storage.embeddings import embed_query, embed_texts
from app.storage.files import (
    KIND_IMAGE,
    InvalidUploadError,
    extract_document_text,
    get_attachment_kind,
    sanitize_filename,
    validate_upload,
)
from app.storage.knowledge import (
    PersonalKnowledgeHit,
    delete_personal_entries,
    extract_knowledge_chunks,
    search_personal_knowledge_index,
    upsert_personal_document,
)
from app.storage.workspace import safe_join, write_atomic


class KnowledgeNotFoundError(Exception):
    """知识库集合或文档不存在或不属于当前用户异常（映射 HTTP 404）。"""


def user_kb_root(user_id: str, cfg: AppSettings = settings) -> Path:
    """返回指定用户个人知识库的物理根目录。"""
    return safe_join(cfg.personal_kb_dir, user_id)


async def _get_owned_collection(
    session: AsyncSession,
    user_id: str,
    collection_id: str,
) -> KnowledgeCollection:
    """按用户归属读取个人知识库集合，不存在或越权时抛出 KnowledgeNotFoundError。"""
    row = (
        await session.exec(
            select(KnowledgeCollection).where(
                KnowledgeCollection.id == collection_id,
                KnowledgeCollection.user_id == user_id,
            )
        )
    ).first()
    if row is None:
        raise KnowledgeNotFoundError("知识库集合不存在")
    return row


async def get_user_kb_usage(
    session: AsyncSession,
    user_id: str,
) -> tuple[int, int]:
    """统计用户个人知识库已入库文档总数与总字节数。"""
    row = (
        await session.exec(
            select(
                func.count(col(KnowledgeDocument.id)),
                func.coalesce(func.sum(KnowledgeDocument.size), 0),
            ).where(KnowledgeDocument.user_id == user_id)
        )
    ).one()
    return int(row[0]), int(row[1])


async def list_collections(
    session: AsyncSession,
    user_id: str,
) -> list[KnowledgeCollection]:
    """按最近更新时间倒序列出当前用户的全部个人知识库集合。"""
    rows = (
        await session.exec(
            select(KnowledgeCollection)
            .where(KnowledgeCollection.user_id == user_id)
            .order_by(col(KnowledgeCollection.updated_at).desc())
        )
    ).all()
    return list(rows)


async def create_collection(
    session: AsyncSession,
    user_id: str,
    name: str,
    description: str = "",
) -> KnowledgeCollection:
    """创建新的个人知识库集合。"""
    clean_name = name.strip()
    if not clean_name:
        raise ValueError("知识库名称不能为空")
    now = utcnow()
    collection = KnowledgeCollection(
        user_id=user_id,
        name=clean_name[:120],
        description=description.strip()[:500],
        created_at=now,
        updated_at=now,
    )
    session.add(collection)
    await session.commit()
    await session.refresh(collection)
    return collection


async def delete_collection(
    session: AsyncSession,
    user_id: str,
    collection_id: str,
    *,
    cfg: AppSettings = settings,
) -> None:
    """删除个人知识库集合、数据库文档记录、索引分块及磁盘文件。"""
    collection = await _get_owned_collection(session, user_id, collection_id)
    await session.delete(collection)
    await session.commit()

    # 先提交数据库级联删除，再异步清理 SQLite 集合分块与物理目录，避免 I/O 异常回滚主事务。
    kb_root = user_kb_root(user_id, cfg)
    await asyncio.to_thread(delete_personal_entries, kb_root / "index.sqlite3", collection_id=collection_id)
    col_dir = safe_join(kb_root, "collections", collection_id)
    if col_dir.exists():
        await asyncio.to_thread(shutil.rmtree, col_dir, True)


async def list_documents(
    session: AsyncSession,
    user_id: str,
    collection_id: str,
) -> list[KnowledgeDocument]:
    """校验集合归属后按上传时间倒序列出集合内全部文档。"""
    await _get_owned_collection(session, user_id, collection_id)
    rows = (
        await session.exec(
            select(KnowledgeDocument)
            .where(
                KnowledgeDocument.collection_id == collection_id,
                KnowledgeDocument.user_id == user_id,
            )
            .order_by(col(KnowledgeDocument.created_at).desc())
        )
    ).all()
    return list(rows)


async def upload_document(
    session: AsyncSession,
    *,
    user_id: str,
    collection_id: str,
    filename: str,
    data: bytes,
    sha256: str = "",
    cfg: AppSettings = settings,
) -> KnowledgeDocument:
    """校验格式与配额后保存文档原件、提取文本并构建个人混合检索索引。"""
    collection = await _get_owned_collection(session, user_id, collection_id)
    clean_name = sanitize_filename(filename)
    digest = sha256.strip().lower() or hashlib.sha256(data).hexdigest()
    ext = validate_upload(clean_name, data, digest, max_bytes=cfg.chat.max_attachment_bytes)
    if get_attachment_kind(ext) == KIND_IMAGE:
        raise InvalidUploadError("个人知识库仅支持文档、Markdown 与代码文本，暂不支持纯图片文件")

    # 同集合内按内容 SHA-256 幂等去重，重复上传直接返回已有文档。
    existing = (
        await session.exec(
            select(KnowledgeDocument).where(
                KnowledgeDocument.collection_id == collection_id,
                KnowledgeDocument.sha256 == digest,
            )
        )
    ).first()
    if existing is not None:
        return existing

    doc_count, total_bytes = await get_user_kb_usage(session, user_id)
    if doc_count >= cfg.security.max_kb_docs_per_user:
        raise QuotaExceededError(f"个人知识库文档数量已达上限（{cfg.security.max_kb_docs_per_user} 篇）")
    if total_bytes + len(data) > cfg.security.max_kb_bytes_per_user:
        limit_mb = cfg.security.max_kb_bytes_per_user >> 20
        raise QuotaExceededError(f"个人知识库存储空间已达上限（{limit_mb} MB）")

    # 先取出标量字段再释放隐式读事务，避免后续磁盘提取与向量请求长期占用数据库连接。
    now = utcnow()
    col_id = collection.id
    col_name = collection.name
    doc = KnowledgeDocument(
        collection_id=col_id,
        user_id=user_id,
        filename=clean_name,
        ext=ext,
        size=len(data),
        sha256=digest,
        stored_path="",
        status="indexing",
        created_at=now,
        updated_at=now,
    )
    rel_dir = f"collections/{col_id}"
    doc.stored_path = f"{rel_dir}/{doc.id}{ext}"
    extracted_rel = f"{rel_dir}/{doc.id}.extracted.md"
    kb_root = user_kb_root(user_id, cfg)
    await session.rollback()

    # 原子落盘原件后执行正文提取与可选向量化；解析或向量失败仅记录状态或降级为纯 FTS5。
    await asyncio.to_thread(write_atomic, safe_join(kb_root, doc.stored_path), data)
    try:
        extracted_text = await asyncio.to_thread(
            extract_document_text,
            ext,
            data,
            temp_dir=safe_join(kb_root, ".temp"),
        )
    except Exception as exc:
        doc.status = "failed"
        doc.error = f"文档解析失败（{type(exc).__name__}）"
        logger.bind(user_id=user_id, collection_id=col_id).warning(
            "个人知识库文档解析失败 filename={}；原因：{}", clean_name, error_reason(exc),
        )
        extracted_text = ""

    if extracted_text:
        await asyncio.to_thread(
            write_atomic,
            safe_join(kb_root, extracted_rel),
            extracted_text.encode("utf-8"),
        )
        doc.extracted_path = extracted_rel
        chunks = extract_knowledge_chunks(extracted_text, chunk_chars=800)
        vectors: list[bytes] | None = None
        if chunks and cfg.agent.embedding.enabled:
            try:
                vectors = await embed_texts(
                    [f"{clean_name}\n{chunk.heading}\n{chunk.body}" for chunk in chunks],
                    cfg.agent.embedding,
                )
            except Exception as exc:
                logger.bind(user_id=user_id).warning(
                    "个人知识库向量生成失败，已降级为纯 FTS5 索引；原因：{}", error_reason(exc),
                )
                vectors = None
        chunk_count = await asyncio.to_thread(
            upsert_personal_document,
            kb_root / "index.sqlite3",
            collection_id=col_id,
            collection_name=col_name,
            document_id=doc.id,
            filename=clean_name,
            chunks=chunks,
            vectors=vectors,
        )
        doc.chunk_count = chunk_count
        doc.status = "ready" if chunk_count > 0 else "failed"
        if chunk_count == 0:
            doc.error = "文档未提取到有效正文片段"
    elif doc.status == "indexing":
        doc.status = "failed"
        doc.error = "文档内容为空或为无文字层扫描件"

    # 重新校验集合归属，防止耗时解析期间集合已被并发删除导致脏写。
    collection = await _get_owned_collection(session, user_id, collection_id)
    collection.doc_count += 1
    collection.total_bytes += doc.size
    collection.updated_at = utcnow()
    doc.updated_at = utcnow()
    session.add(collection)
    session.add(doc)
    await session.commit()
    await session.refresh(doc)
    return doc


async def delete_document(
    session: AsyncSession,
    user_id: str,
    collection_id: str,
    document_id: str,
    *,
    cfg: AppSettings = settings,
) -> None:
    """删除单篇个人知识库文档、更新集合统计并清理索引与磁盘文件。"""
    collection = await _get_owned_collection(session, user_id, collection_id)
    doc = (
        await session.exec(
            select(KnowledgeDocument).where(
                KnowledgeDocument.id == document_id,
                KnowledgeDocument.collection_id == collection_id,
                KnowledgeDocument.user_id == user_id,
            )
        )
    ).first()
    if doc is None:
        raise KnowledgeNotFoundError("知识库文档不存在")

    stored_path = doc.stored_path
    extracted_path = doc.extracted_path
    doc_size = doc.size

    await session.delete(doc)
    collection.doc_count = max(0, collection.doc_count - 1)
    collection.total_bytes = max(0, collection.total_bytes - doc_size)
    collection.updated_at = utcnow()
    session.add(collection)
    await session.commit()

    # 数据库删除提交后再清理 SQLite 索引与原件/提取文件，避免磁盘异常导致幽灵记录。
    kb_root = user_kb_root(user_id, cfg)
    await asyncio.to_thread(delete_personal_entries, kb_root / "index.sqlite3", document_id=document_id)
    for rel in (stored_path, extracted_path):
        if rel:
            try:
                safe_join(kb_root, rel).unlink(missing_ok=True)
            except OSError:
                pass


async def search_personal_knowledge(
    *,
    user_id: str,
    query: str,
    collection_id: str = "",
    limit: int = 4,
    cfg: AppSettings = settings,
) -> list[PersonalKnowledgeHit]:
    """在当前用户专属 SQLite 混合索引中执行 FTS5 + 向量 RRF 检索。"""
    index_path = user_kb_root(user_id, cfg) / "index.sqlite3"
    if not index_path.is_file():
        return []
    query_vec = await embed_query(query, cfg.agent.embedding) if cfg.agent.embedding.enabled else None
    return await asyncio.to_thread(
        search_personal_knowledge_index,
        index_path,
        query,
        collection_id=collection_id,
        query_vector=query_vec,
        limit=max(1, min(10, limit)),
    )
