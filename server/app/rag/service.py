"""个人知识库集合与文档管理、向量索引构建及跨会话检索服务。"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import shutil

from loguru import logger
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.config import config
from app.core.database import utcnow
from app.core.cancellation import await_uninterruptible
from app.core.logger import error_reason
from app.models import KnowledgeCollection, KnowledgeDocument
from app.schemas.knowledge import KnowledgeCollectionResp, KnowledgeOverviewResp
from app.rag import store
from app.storage.files import (
    extract_document_text,
    sanitize_filename,
    validate_upload,
)
from app.storage.workspace import safe_join, write_atomic


class KnowledgeNotFoundError(Exception):
    """知识库集合或文档不存在或不属于当前用户异常（映射 HTTP 404）。"""


async def _get_owned_collection(
    session: AsyncSession,
    user_id: str,
    collection_id: str,
) -> KnowledgeCollection:
    """按用户归属读取个人知识库集合。"""
    statement = select(KnowledgeCollection).where(
        KnowledgeCollection.id == collection_id,
        KnowledgeCollection.user_id == user_id,
    )
    row = (await session.exec(statement)).first()
    if row is None:
        raise KnowledgeNotFoundError("知识库集合不存在")
    return row


async def get_overview(
    session: AsyncSession,
    user_id: str,
) -> KnowledgeOverviewResp:
    """从文档事实聚合集合与用户统计，不维护可漂移的计数列。"""
    stats = (
        select(
            KnowledgeDocument.collection_id.label("collection_id"),
            func.count(KnowledgeDocument.id).label("doc_count"),
            func.coalesce(func.sum(KnowledgeDocument.size), 0).label("total_bytes"),
        )
        .where(KnowledgeDocument.user_id == user_id)
        .group_by(KnowledgeDocument.collection_id)
        .subquery()
    )
    rows = (
        await session.exec(
            select(KnowledgeCollection, stats.c.doc_count, stats.c.total_bytes)
            .outerjoin(stats, stats.c.collection_id == KnowledgeCollection.id)
            .where(KnowledgeCollection.user_id == user_id)
            .order_by(col(KnowledgeCollection.updated_at).desc())
        )
    ).all()
    collections: list[KnowledgeCollectionResp] = []
    total_docs = 0
    total_bytes = 0
    for item, doc_count, bytes_count in rows:
        docs = int(doc_count or 0)
        size = int(bytes_count or 0)
        total_docs += docs
        total_bytes += size
        collections.append(KnowledgeCollectionResp(
            id=item.id,
            name=item.name,
            description=item.description,
            doc_count=docs,
            total_bytes=size,
            created_at=item.created_at,
            updated_at=item.updated_at,
        ))
    return KnowledgeOverviewResp(
        collections=collections,
        total_docs=total_docs,
        total_bytes=total_bytes,
    )


async def create_collection(
    session: AsyncSession,
    user_id: str,
    name: str,
    description: str = "",
) -> KnowledgeCollection:
    """创建新的个人知识库集合。"""
    now = utcnow()
    collection = KnowledgeCollection(
        user_id=user_id,
        name=name.strip(),
        description=description.strip(),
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
) -> None:
    """删除个人知识库集合、数据库文档记录、索引分块及磁盘文件。"""
    collection = await _get_owned_collection(session, user_id, collection_id)
    await asyncio.to_thread(store.delete_chunks, collection_id=collection_id)
    await session.delete(collection)
    await session.commit()

    kb_root = safe_join(config.settings.personal_kb_dir, user_id)
    col_dir = safe_join(kb_root, "collections", collection_id)
    if col_dir.exists():
        try:
            await asyncio.to_thread(shutil.rmtree, col_dir, True)
        except OSError as exc:
            logger.bind(user_id=user_id, collection_id=collection_id).warning(
                "清理个人知识库目录失败；原因：{}", error_reason(exc),
            )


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
) -> KnowledgeDocument:
    """校验归属与大小后保存文档原件、提取文本并构建个人向量索引，异常时零残留清理。"""
    collection = await _get_owned_collection(session, user_id, collection_id)
    clean_name = sanitize_filename(filename)
    digest = hashlib.sha256(data).hexdigest()
    ext = await asyncio.to_thread(
        validate_upload, clean_name, data, max_bytes=config.settings.chat.max_attachment_bytes,
    )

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
    kb_root = safe_join(config.settings.personal_kb_dir, user_id)
    stored_file = safe_join(kb_root, doc.stored_path)
    extracted_file = safe_join(kb_root, extracted_rel)
    # 结束只读事务，避免后续磁盘提取与远程向量请求占用数据库连接。
    await session.commit()

    # 将全部磁盘与 Chroma 写入纳入统一异常/取消清理边界，杜绝中途失败泄漏孤儿文件或索引。
    indexed = False
    committed = False

    async def _cleanup_partial() -> None:
        """回滚数据库并清理已写入的磁盘文件与个人知识库索引条目。"""
        if committed:
            # 提交成功后的取消或刷新失败不能删除数据库已经引用的文件与索引。
            return
        await session.rollback()
        with contextlib.suppress(OSError):
            stored_file.unlink(missing_ok=True)
        with contextlib.suppress(OSError):
            extracted_file.unlink(missing_ok=True)
        if indexed:
            await asyncio.to_thread(store.delete_chunks, document_id=doc.id)

    try:
        await asyncio.to_thread(write_atomic, stored_file, data, private=True)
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
            await asyncio.to_thread(write_atomic, extracted_file, extracted_text.encode("utf-8"), private=True)
            doc.extracted_path = extracted_rel
            rows = store.document_rows(extracted_text, {
                "source_type": "personal", "user_id": user_id, "collection_id": col_id,
                "collection_name": col_name, "document_id": doc.id, "filename": clean_name,
            })
            indexed = True
            chunk_count = await await_uninterruptible(asyncio.to_thread(store.write_chunks, rows))
            doc.chunk_count = chunk_count
            doc.status = "ready" if chunk_count > 0 else "failed"
            if chunk_count == 0:
                doc.error = "文档未提取到有效正文片段"
        elif doc.status == "indexing":
            doc.status = "failed"
            doc.error = "文档内容为空或为无文字层扫描件"

        collection.updated_at = utcnow()
        doc.updated_at = utcnow()
        session.add(collection)
        session.add(doc)
        try:
            await await_uninterruptible(session.commit())
        except asyncio.CancelledError:
            # 提交过程已被屏蔽取消；再次抛出时无法区分服务端是否已提交，
            # 此时保留文件，宁可留下孤儿也不能删除可能已提交的记录所指向内容。
            committed = True
            raise
        committed = True
        await session.refresh(doc)
        return doc
    except IntegrityError:
        await _cleanup_partial()
        winner = (
            await session.exec(
                select(KnowledgeDocument).where(
                    KnowledgeDocument.collection_id == collection_id,
                    KnowledgeDocument.sha256 == digest,
                )
            )
        ).first()
        if winner is None:
            raise
        return winner
    except BaseException:
        await _cleanup_partial()
        raise


async def delete_document(
    session: AsyncSession,
    user_id: str,
    collection_id: str,
    document_id: str,
) -> None:
    """删除单篇个人知识库文档、更新集合时间并清理索引与磁盘文件。"""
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
    await asyncio.to_thread(store.delete_chunks, document_id=document_id)
    await session.delete(doc)
    collection.updated_at = utcnow()
    session.add(collection)
    await session.commit()

    kb_root = safe_join(config.settings.personal_kb_dir, user_id)
    for rel in (stored_path, extracted_path):
        if rel:
            try:
                safe_join(kb_root, rel).unlink(missing_ok=True)
            except OSError as exc:
                logger.bind(user_id=user_id, collection_id=collection_id, document_id=document_id).warning(
                    "清理个人知识库文件失败 path={}；原因：{}", rel, error_reason(exc),
                )
