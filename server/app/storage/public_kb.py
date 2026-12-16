"""构建和检索静态公共计算机知识库的只读 FTS5 全文索引，仅采纳清单已校验正文。"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import quote

from app.storage.documents import (
    extract_knowledge_chunks,
    extract_query_terms,
    tokenize_search_terms,
)
from app.storage.workspace import safe_join

_BUILD_LOCK = threading.Lock()


@dataclass(frozen=True)
class KnowledgeHit:
    """命中的公共知识库原文片段及其固定版本出处。"""

    title: str
    heading: str
    body: str
    url: str
    license: str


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
        title_terms = " ".join(tokenize_search_terms(title))
        for chunk in extract_knowledge_chunks(body, chunk_chars=800):
            yield (
                title_terms,
                " ".join(tokenize_search_terms(chunk.heading)),
                " ".join(tokenize_search_terms(chunk.body)),
                title,
                chunk.heading,
                chunk.body,
                url,
                doc["license"],
            )


def _ensure_index(root: Path) -> Path:
    """清单变化时在临时目录重建索引，提交后原子替换，避免并发读到半成品。"""
    index = safe_join(root, "index", "knowledge.sqlite3")
    with _BUILD_LOCK:
        manifest = safe_join(root, "manifest.json").read_bytes()
        version = hashlib.sha256(b"fts5-v3:" + manifest).hexdigest()
        if index.is_file():
            try:
                with closing(sqlite3.connect(index.as_uri() + "?mode=ro", uri=True)) as db:
                    if db.execute("SELECT version FROM metadata").fetchone() == (version,):
                        return index
            except sqlite3.DatabaseError:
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
    terms = extract_query_terms(query)
    if not terms:
        return []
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
