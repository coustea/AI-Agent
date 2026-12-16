"""用户专属个人知识库存储：SQLite WAL + FTS5 词法索引 + 可选 NumPy 向量 RRF 混合检索。"""

from __future__ import annotations

import sqlite3
import threading
import weakref
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from app.storage.documents import (
    DocumentChunk,
    extract_query_terms,
    tokenize_search_terms,
)
from app.storage.embeddings import cosine_top_k

_WRITE_LOCKS: weakref.WeakValueDictionary[Path, threading.Lock] = weakref.WeakValueDictionary()
_WRITE_LOCKS_GUARD = threading.Lock()


def _write_lock(index_path: Path) -> threading.Lock:
    """按个人索引文件路径返回写互斥线程锁，仅串行化写操作而不阻塞 WAL 并发只读查询。"""
    resolved = index_path.resolve()
    with _WRITE_LOCKS_GUARD:
        lock = _WRITE_LOCKS.get(resolved)
        if lock is None:
            lock = threading.Lock()
            _WRITE_LOCKS[resolved] = lock
        return lock


@dataclass(frozen=True)
class PersonalKnowledgeHit:
    """命中的个人知识库文档片段与归属元数据。"""

    collection_id: str
    collection_name: str
    document_id: str
    filename: str
    heading: str
    body: str
    score: float


def _ensure_personal_schema(db: sqlite3.Connection) -> None:
    """确保个人知识库 SQLite 启用 WAL 并具备 FTS5 全文表与可选向量表（仅写路径调用）。"""
    db.execute("PRAGMA journal_mode=WAL")
    db.execute(
        """
        CREATE VIRTUAL TABLE IF NOT EXISTS personal_chunks USING fts5(
            doc_title, section, words,
            collection_id UNINDEXED, collection_name UNINDEXED,
            document_id UNINDEXED, filename UNINDEXED,
            heading UNINDEXED, body UNINDEXED,
            tokenize = "unicode61 tokenchars '+#_'"
        )
        """
    )
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS personal_vectors (
            chunk_rowid INTEGER PRIMARY KEY,
            collection_id TEXT NOT NULL,
            document_id TEXT NOT NULL,
            dim INTEGER NOT NULL,
            vec BLOB NOT NULL
        )
        """
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_personal_vectors_doc ON personal_vectors(document_id)"
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_personal_vectors_col ON personal_vectors(collection_id)"
    )


def upsert_personal_document(
    index_path: Path,
    *,
    collection_id: str,
    collection_name: str,
    document_id: str,
    filename: str,
    chunks: list[DocumentChunk],
    vectors: list[bytes] | None = None,
) -> int:
    """在个人知识库索引中增量替换单篇文档的 FTS5 分块与可选向量记录。"""
    index_path.parent.mkdir(parents=True, exist_ok=True)
    # 索引侧保留单字与双字中文词元，确保单字中文查询（如“锁”“树”）与词组查询均可命中。
    title_terms = " ".join(tokenize_search_terms(filename, include_single_cjk=True))
    use_vectors = vectors is not None and len(vectors) == len(chunks)
    with _write_lock(index_path), closing(sqlite3.connect(index_path)) as db, db:
        _ensure_personal_schema(db)
        db.execute("DELETE FROM personal_vectors WHERE document_id = ?", (document_id,))
        db.execute("DELETE FROM personal_chunks WHERE document_id = ?", (document_id,))
        for idx, chunk in enumerate(chunks):
            cursor = db.execute(
                "INSERT INTO personal_chunks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    title_terms,
                    " ".join(tokenize_search_terms(chunk.heading, include_single_cjk=True)),
                    " ".join(tokenize_search_terms(chunk.body, include_single_cjk=True)),
                    collection_id,
                    collection_name,
                    document_id,
                    filename,
                    chunk.heading,
                    chunk.body,
                ),
            )
            if use_vectors and vectors is not None and cursor.lastrowid is not None:
                vec = vectors[idx]
                dim = len(vec) // 4
                if dim > 0:
                    db.execute(
                        "INSERT INTO personal_vectors VALUES (?, ?, ?, ?, ?)",
                        (cursor.lastrowid, collection_id, document_id, dim, vec),
                    )
    return len(chunks)


def delete_personal_entries(
    index_path: Path,
    *,
    document_id: str | None = None,
    collection_id: str | None = None,
) -> None:
    """按文档 ID 或集合 ID 从个人知识库索引中清理对应的 FTS5 与向量分块。"""
    if not index_path.is_file() or (document_id is None and collection_id is None):
        return
    column, value = ("document_id", document_id) if document_id is not None else ("collection_id", collection_id)
    with _write_lock(index_path), closing(sqlite3.connect(index_path)) as db, db:
        _ensure_personal_schema(db)
        db.execute(f"DELETE FROM personal_vectors WHERE {column} = ?", (value,))
        db.execute(f"DELETE FROM personal_chunks WHERE {column} = ?", (value,))


def search_personal_knowledge_index(
    index_path: Path,
    query: str,
    *,
    collection_id: str = "",
    query_vector: bytes | None = None,
    limit: int = 4,
) -> list[PersonalKnowledgeHit]:
    """无写锁、无 DDL 的只读 FTS5 + 向量 RRF 混合检索；无向量时自动降级纯 BM25。"""
    if not index_path.is_file() or limit <= 0:
        return []
    terms = extract_query_terms(query)
    if not terms and not query_vector:
        return []

    lexical_ranks: dict[int, int] = {}
    vector_ranks: dict[int, int] = {}
    rows_by_id: dict[int, tuple[str, str, str, str, str, str]] = {}

    try:
        with closing(sqlite3.connect(index_path.as_uri() + "?mode=ro", uri=True)) as db:
            if terms:
                expression = " OR ".join(f'"{term}"' for term in sorted(terms))
                sql = (
                    "SELECT rowid, collection_id, collection_name, document_id, filename, heading, body, "
                    "bm25(personal_chunks, 1.5, 4.0, 1.0) AS score "
                    "FROM personal_chunks WHERE personal_chunks MATCH ?"
                )
                params: list[object] = [expression]
                if collection_id:
                    sql += " AND collection_id = ?"
                    params.append(collection_id)
                sql += " ORDER BY score, rowid LIMIT 40"
                for rank, row in enumerate(db.execute(sql, params), start=1):
                    rowid = int(row[0])
                    lexical_ranks[rowid] = rank
                    rows_by_id[rowid] = (row[1], row[2], row[3], row[4], row[5], row[6])

            if query_vector:
                dim = len(query_vector) // 4
                if dim > 0:
                    vec_sql = "SELECT chunk_rowid, vec FROM personal_vectors WHERE dim = ?"
                    vec_params: list[object] = [dim]
                    if collection_id:
                        vec_sql += " AND collection_id = ?"
                        vec_params.append(collection_id)
                    candidates = [(int(r[0]), bytes(r[1])) for r in db.execute(vec_sql, vec_params)]
                    top_vec = cosine_top_k(query_vector, candidates, limit=40)
                    missing_ids = [rowid for rowid, _ in top_vec if rowid not in rows_by_id]
                    if missing_ids:
                        placeholders = ",".join("?" for _ in missing_ids)
                        fetch_sql = (
                            "SELECT rowid, collection_id, collection_name, document_id, filename, heading, body "
                            f"FROM personal_chunks WHERE rowid IN ({placeholders})"
                        )
                        for row in db.execute(fetch_sql, missing_ids):
                            rows_by_id[int(row[0])] = (row[1], row[2], row[3], row[4], row[5], row[6])
                    for rank, (rowid, _) in enumerate(top_vec, start=1):
                        if rowid in rows_by_id:
                            vector_ranks[rowid] = rank
    except sqlite3.OperationalError:
        return []

    if not rows_by_id:
        return []

    fused: list[tuple[float, int]] = []
    for rowid in rows_by_id:
        score = 0.0
        if rowid in lexical_ranks:
            score += 1.0 / (60.0 + lexical_ranks[rowid])
        if rowid in vector_ranks:
            score += 1.0 / (60.0 + vector_ranks[rowid])
        if score > 0.0:
            fused.append((score, rowid))

    results: list[PersonalKnowledgeHit] = []
    per_doc: dict[str, int] = {}
    for score, rowid in sorted(fused, key=lambda item: (-item[0], item[1])):
        col_id, col_name, doc_id, filename, heading, body = rows_by_id[rowid]
        if per_doc.get(doc_id, 0) >= 2:
            continue
        per_doc[doc_id] = per_doc.get(doc_id, 0) + 1
        results.append(
            PersonalKnowledgeHit(
                collection_id=col_id,
                collection_name=col_name,
                document_id=doc_id,
                filename=filename,
                heading=heading,
                body=body,
                score=round(score, 6),
            )
        )
        if len(results) >= limit:
            break
    return results
