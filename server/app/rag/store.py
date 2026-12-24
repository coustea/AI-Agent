"""基础 RAG 向量引擎：分块封装、OpenCode Go 嵌入、ChromaDB 持久化与范围检索。"""

from __future__ import annotations

import os
import time
from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from itertools import batched
from pathlib import Path
from typing import Any, Literal

import chromadb
import httpx

from app.core import config
from app.storage.documents import split_document

Scope = Literal["all", "public", "personal"]

_EMBED_MAX_ATTEMPTS = 3
_RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
# 单波并行 8 个嵌入请求，批量入库时提高吞吐，同时限制并发与内存占用。
_EMBED_CONCURRENCY = 8


@lru_cache(maxsize=4)
def _client(path: Path) -> Any:
    """按解析后的持久化目录缓存本地 Chroma 客户端，避免并发重复建连。"""
    path.mkdir(parents=True, exist_ok=True)
    return chromadb.PersistentClient(path=str(path))


def collection() -> chromadb.Collection:
    """获取或创建统一的本地知识库 Chroma 向量集合。"""
    return _client(config.settings.chroma_dir.resolve()).get_or_create_collection(
        "knowledge",
        embedding_function=None,
        configuration={"hnsw": {"space": "cosine"}},
    )


@lru_cache(maxsize=1)
def _http_client() -> httpx.Client:
    """复用长连接 HTTP 客户端调用嵌入接口，避免每次检索重新做 TCP/TLS 握手。"""
    return httpx.Client(timeout=60.0)


@lru_cache(maxsize=64)
def _embed_query_cached(base_url: str, model: str, text: str) -> tuple[float, ...]:
    """缓存单条检索词向量，重复或相近轮次复用结果，降低远程嵌入延迟。"""
    return tuple(embed([text])[0])


def embed(texts: list[str]) -> list[list[float]]:
    """直连 OpenCode Go 嵌入接口生成向量，API Key 从环境变量 OPENCODE_API_KEY 读取。"""
    if not texts:
        return []
    key = os.environ.get("OPENCODE_API_KEY", "").strip()
    if not key:
        raise ValueError("知识库向量化需要设置环境变量 OPENCODE_API_KEY")

    rag = config.settings.rag
    url = f"{rag.base_url.rstrip('/')}/embeddings"
    headers = {"Authorization": f"Bearer {key}"}
    payload = {"model": rag.model, "input": texts}
    client = _http_client()

    response: httpx.Response | None = None
    for attempt in range(_EMBED_MAX_ATTEMPTS):
        try:
            response = client.post(url, headers=headers, json=payload, timeout=60)
            response.raise_for_status()
            break
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code not in _RETRYABLE_STATUS or attempt + 1 >= _EMBED_MAX_ATTEMPTS:
                raise
        except httpx.TransportError:
            if attempt + 1 >= _EMBED_MAX_ATTEMPTS:
                raise
        time.sleep(0.5 * (2**attempt))

    assert response is not None
    rows = sorted(response.json()["data"], key=lambda row: row["index"])
    if [row["index"] for row in rows] != list(range(len(texts))):
        raise ValueError("向量接口返回的序号与输入片段不匹配")
    return [row["embedding"] for row in rows]


def document_rows(
    text: str,
    metadata: dict[str, str],
) -> Iterator[tuple[str, str, dict[str, str]]]:
    """按标题与段落切分正文，产出 Chroma 写入所需的 (id, body, metadata) 元组。"""
    limit = config.settings.rag.chunk_chars
    for chunk in split_document(text, limit):
        yield (
            f"{metadata['source_type']}:{metadata['document_id']}:{chunk.chunk_id}",
            chunk.body,
            {**metadata, "heading": chunk.heading},
        )


def write_chunks(rows: Iterable[tuple[str, str, dict[str, str]]]) -> int:
    """分批并行向量化片段并按输入顺序幂等写入本地 Chroma 集合，返回写入片段总数。"""
    index = collection()
    batch_size = config.settings.rag.batch_size
    count = 0
    for wave in batched(rows, batch_size * _EMBED_CONCURRENCY):
        batches = [wave[i:i + batch_size] for i in range(0, len(wave), batch_size)]
        payloads = [
            [f"{meta['filename']}\n{meta['heading']}\n{body}" for _, body, meta in batch]
            for batch in batches
        ]
        # 嵌入接口推理耗时远高于本地 Chroma 写入，同一波次并行请求后仍按批顺序 upsert，
        # 保证每个片段使用自己的向量且重复执行保持幂等。
        with ThreadPoolExecutor(max_workers=len(payloads)) as pool:
            vectors_by_batch = list(pool.map(embed, payloads))
        for batch, vectors in zip(batches, vectors_by_batch):
            ids, documents, metadata = zip(*batch)
            index.upsert(
                ids=list(ids),
                documents=list(documents),
                embeddings=vectors,
                metadatas=list(metadata),
            )
            count += len(batch)
    return count


def delete_chunks(*, document_id: str = "", collection_id: str = "") -> None:
    """按文档 ID 或集合 ID 清理 Chroma 中对应的向量片段。"""
    filters: list[dict[str, str]] = []
    if document_id:
        filters.append({"document_id": document_id})
    if collection_id:
        filters.append({"collection_id": collection_id})
    if not filters:
        raise ValueError("清理向量片段时至少需指定 document_id 或 collection_id")
    where: dict[str, Any] = filters[0] if len(filters) == 1 else {"$and": filters}
    collection().delete(where=where)


def search(
    query: str,
    *,
    user_id: str = "",
    scope: Scope = "all",
    collection_id: str = "",
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """按可见范围执行一次余弦向量检索，个人资料的 user_id 由调用方从登录身份注入。"""
    cleaned = query.strip()
    if not cleaned or (scope == "personal" and not user_id):
        return []
    public: dict[str, Any] = {"source_type": "public"}
    personal: dict[str, Any] = {"user_id": user_id}
    if collection_id:
        personal = {"$and": [personal, {"collection_id": collection_id}]}
    where: dict[str, Any] = public
    if user_id and scope != "public":
        where = personal if scope == "personal" else {"$or": [personal, public]}

    index = collection()
    if not index.get(where=where, limit=1, include=[])["ids"]:
        return []
    top_k = min(max(limit or config.settings.rag.top_k, 1), 20)
    rag = config.settings.rag
    query_vec = list(_embed_query_cached(rag.base_url, rag.model, cleaned))
    result = index.query(
        query_embeddings=[query_vec],
        where=where,
        n_results=top_k,
        include=["documents", "metadatas", "distances"],
    )
    return [
        {**meta, "body": body, "score": 1 - distance}
        for meta, body, distance in zip(
            result["metadatas"][0], result["documents"][0], result["distances"][0],
        )
    ]
