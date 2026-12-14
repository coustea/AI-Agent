"""构建和检索计算机知识库的本地全文索引，仅采纳同步清单中的已校验正文。"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
import weakref
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import quote

from app.storage.documents import DocumentChunk, split_document
from app.storage.embeddings import cosine_top_k
from app.storage.workspace import safe_join

_BUILD_LOCK = threading.Lock()
_PERSONAL_LOCKS: weakref.WeakValueDictionary[Path, threading.Lock] = weakref.WeakValueDictionary()
_PERSONAL_LOCKS_GUARD = threading.Lock()
_WORDS = re.compile(r"b\+树|[a-z0-9_]+(?:\+\+|#)?|[\u4e00-\u9fff]+")
_QUESTION_WORDS = re.compile(r"请问|帮我|解释一下|为什么|是什么|什么是|怎么|如何|需要|有哪些")


def _personal_lock(index_path: Path) -> threading.Lock:
    """按个人索引文件路径返回进程内线程锁，串行化工作线程内的 SQLite 读写。"""
    resolved = index_path.resolve()
    with _PERSONAL_LOCKS_GUARD:
        lock = _PERSONAL_LOCKS.get(resolved)
        if lock is None:
            lock = threading.Lock()
            _PERSONAL_LOCKS[resolved] = lock
        return lock


def _extract_query_terms(query: str) -> set[str]:
    """清洗常见提问虚词并切分最多 20 个检索词元，供公共库与个人库共用。"""
    return set(list(dict.fromkeys(_terms(_QUESTION_WORDS.sub(" ", query[:200]))))[:20])


def extract_knowledge_chunks(text: str, *, chunk_chars: int = 800) -> list[DocumentChunk]:
    """按标题与段落切分知识库正文，剥离重复 Markdown 标题行与 [TOC] 占位块。"""
    chunks: list[DocumentChunk] = []
    for chunk in split_document(text, chunk_chars=chunk_chars):
        excerpt = re.sub(r"^#{1,6}\s+[^\n]+", "", chunk.body).strip()
        if not excerpt or excerpt == "[TOC]":
            continue
        chunks.append(DocumentChunk(len(chunks) + 1, chunk.heading, excerpt))
    return chunks


@dataclass(frozen=True)
class KnowledgeHit:
    """命中的公共知识库原文片段及其固定版本出处。"""

    title: str
    heading: str
    body: str
    url: str
    license: str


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


def _terms(text: str) -> Iterator[str]:
    """中文用相邻双字匹配，英文保留技术词，避免把 C++ 和 C# 混在一起。"""
    for word in _WORDS.findall(text.lower().replace("b+ 树", "b+树")):
        if word[0].isascii():
            yield word
        else:
            for index in range(len(word) - 1):
                yield word[index:index + 2]


def _rows(corpus: Path, documents: list[dict[str, str]]) -> Iterator[tuple[str, ...]]:
    """逐篇核对清单、去掉 YAML 文件头并按标题和段落切分，保留原始章节位置。"""
    for doc in documents:
        path = safe_join(corpus, doc["path"])
        raw = path.read_text(encoding="utf-8")
        body = raw.partition("\n---\n")[2].strip()
        if not body or hashlib.sha256(body.encode()).hexdigest() != doc["content_sha256"]:
            raise ValueError(f"知识库正文校验失败: {doc['path']}")

        repo, commit, source = doc["source_repo"], doc["commit"], doc["source_path"]
        if not (re.fullmatch(r"[\w.-]+/[\w.-]+", repo) and re.fullmatch(r"[0-9a-f]{40}", commit)
                and source and not Path(source).is_absolute() and ".." not in Path(source).parts):
            raise ValueError("知识库来源无效")
        url = f"https://github.com/{repo}/blob/{commit}/{quote(source)}"
        title = doc["title"]
        title_terms = " ".join(_terms(title))
        for chunk in extract_knowledge_chunks(body, chunk_chars=800):
            yield (
                title_terms, " ".join(_terms(chunk.heading)), " ".join(_terms(chunk.body)),
                title, chunk.heading, chunk.body, url, doc["license"],
            )


def _ensure_index(root: Path) -> Path:
    """清单变化时在临时目录重建索引，提交后原子替换，避免并发读到半成品。"""
    index = safe_join(root, "index", "knowledge.sqlite3")
    with _BUILD_LOCK:
        manifest = safe_join(root, "manifest.json").read_bytes()
        version = hashlib.sha256(b"fts5-v2:" + manifest).hexdigest()
        if index.is_file():
            try:
                with closing(sqlite3.connect(index.as_uri() + "?mode=ro", uri=True)) as db:
                    if db.execute("SELECT version FROM metadata").fetchone() == (version,):
                        return index
            except sqlite3.DatabaseError:
                # 索引是可重建缓存，仍需用当前清单重新校验语料。
                pass

        documents = json.loads(manifest)["documents"]
        if not isinstance(documents, list) or not documents:
            raise ValueError("本地知识库清单为空")
        index.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=index.parent) as tmp:
            staged = Path(tmp) / index.name
            with closing(sqlite3.connect(staged)) as db, db:
                db.execute("CREATE TABLE metadata(version TEXT)")
                db.execute("INSERT INTO metadata VALUES (?)", (version,))
                db.execute("""
                    CREATE VIRTUAL TABLE chunks USING fts5(
                        topic, section, words, title UNINDEXED, heading UNINDEXED,
                        body UNINDEXED, url UNINDEXED, license UNINDEXED,
                        tokenize = "unicode61 tokenchars '+#_'"
                    )
                """)
                db.executemany(
                    "INSERT INTO chunks VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    _rows(safe_join(root, "corpus"), documents),
                )
            staged.replace(index)
    return index


def search_knowledge_base(root: Path, query: str) -> list[KnowledgeHit]:
    """按章节、正文与篇名的 BM25 相关性检索，过滤弱匹配，每篇最多取一段。"""
    terms = _extract_query_terms(query)
    if not terms:
        return []
    # 只用分词后的字面量组成 MATCH 表达式，用户输入不能成为 FTS 运算符。
    expression = " OR ".join(f'"{term}"' for term in sorted(terms))
    index = _ensure_index(root)
    candidates: list[tuple[float, KnowledgeHit]] = []
    with closing(sqlite3.connect(index.as_uri() + "?mode=ro", uri=True)) as db:
        rows = db.execute("""
            SELECT title, heading, body, url, license, topic, section, words,
                   bm25(chunks, 1.5, 5.0, 1.0) AS score
            FROM chunks WHERE chunks MATCH ?
            ORDER BY score, rowid LIMIT 80
        """, (expression,))
        for title, heading, body, url, license_name, topic, section, words, score in rows:
            title_terms = set(topic.split())
            body_matches = terms.intersection(words.split())
            evidence = body_matches | terms.intersection(section.split())
            if not evidence or len(evidence | (terms & title_terms)) * 2 <= len(terms):
                continue
            # BM25 偏好短段落。优先保留正文覆盖问题的段落，避免目录和引言挤掉讲解。
            relevance = -score * (1 + len(body_matches) / len(terms))
            if title_terms == terms:
                relevance *= 1.5
            if "为什么" in query and "为什么" in heading:
                relevance *= 1.3
            relevance *= min(1.0, 0.5 + len(body) / 600)
            candidates.append((relevance, KnowledgeHit(title, heading, body, url, license_name)))

    hits: dict[str, KnowledgeHit] = {}
    for _, hit in sorted(candidates, key=lambda item: item[0], reverse=True):
        hits.setdefault(hit.url, hit)
        if len(hits) == 3:
            break
    return list(hits.values())


def _ensure_personal_schema(db: sqlite3.Connection) -> None:
    """确保个人知识库 SQLite 启用 WAL 并具备 FTS5 全文表与可选向量表。"""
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
    title_terms = " ".join(_terms(filename))
    use_vectors = vectors is not None and len(vectors) == len(chunks)
    with _personal_lock(index_path), closing(sqlite3.connect(index_path)) as db, db:
        _ensure_personal_schema(db)
        db.execute("DELETE FROM personal_vectors WHERE document_id = ?", (document_id,))
        db.execute("DELETE FROM personal_chunks WHERE document_id = ?", (document_id,))
        for idx, chunk in enumerate(chunks):
            cursor = db.execute(
                "INSERT INTO personal_chunks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    title_terms,
                    " ".join(_terms(chunk.heading)),
                    " ".join(_terms(chunk.body)),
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
    # 同时提供时优先按更细粒度的 document_id 清理，避免误删同集合其他文档。
    column, value = ("document_id", document_id) if document_id is not None else ("collection_id", collection_id)
    with _personal_lock(index_path), closing(sqlite3.connect(index_path)) as db, db:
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
    """执行个人知识库 FTS5 + 向量 RRF 混合检索；无向量时自动降级纯 BM25。"""
    if not index_path.is_file() or limit <= 0:
        return []
    terms = _extract_query_terms(query)
    if not terms and not query_vector:
        return []

    lexical_ranks: dict[int, int] = {}
    vector_ranks: dict[int, int] = {}
    rows_by_id: dict[int, tuple[str, str, str, str, str, str]] = {}

    with _personal_lock(index_path), closing(sqlite3.connect(index_path)) as db:
        _ensure_personal_schema(db)
        # 第一路：FTS5 词法 BM25 召回（按文件名 1.5、章节标题 4.0、正文 1.0 加权）。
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

        # 第二路：同维度向量余弦召回，仅对词法路未命中的 rowid 补查原文内容。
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

    if not rows_by_id:
        return []

    # RRF (k=60) 融合词法与语义两路排序，每篇文档最多取 2 段保证召回多样性。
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
    # 按 (-score, rowid) 确定性排序，确保同分片段在多次检索间顺序稳定。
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
