"""可选 OpenAI 兼容向量编码与本地 NumPy 余弦相似度计算。

默认未配置；启用时直连外部 /embeddings，不属于聊天 Run Usage，也不经过 ModelGate。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import httpx
import numpy as np
from loguru import logger

from app.core.config import EmbeddingSettings
from app.core.logger import error_reason


async def embed_texts(
    texts: Sequence[str],
    cfg: EmbeddingSettings,
) -> list[bytes]:
    """按批调用 OpenAI 兼容 /embeddings 接口，并返回 L2 归一化的 float32 字节向量。"""
    if not cfg.enabled or not texts:
        return []
    url = f"{cfg.base_url.rstrip('/')}/embeddings"
    headers = {
        "Authorization": f"Bearer {cfg.api_key}",
        "Content-Type": "application/json",
    }
    vectors: list[bytes] = []
    async with httpx.AsyncClient(timeout=cfg.timeout) as client:
        for start in range(0, len(texts), cfg.batch_size):
            # 单片段截断至 4000 字符，防止超长异常文本触发向量模型 Token 上限报错。
            batch = [item[:4000] for item in texts[start : start + cfg.batch_size]]
            body: dict[str, Any] = {"model": cfg.model, "input": batch}
            if cfg.dimensions is not None:
                body["dimensions"] = cfg.dimensions
            response = await client.post(url, headers=headers, json=body)
            response.raise_for_status()
            payload = response.json()
            data = sorted(payload.get("data") or [], key=lambda item: item.get("index", 0))
            if len(data) != len(batch):
                raise ValueError("向量接口返回条目数与输入批次不匹配")
            # 整批一次性矩阵 L2 归一化，后续余弦检索只需直接做矩阵点积。
            matrix = np.asarray([item["embedding"] for item in data], dtype=np.float32)
            norms = np.linalg.norm(matrix, axis=1, keepdims=True)
            matrix = np.divide(matrix, norms, out=matrix, where=norms > 0.0)
            vectors.extend(row.tobytes() for row in matrix)
    return vectors


async def embed_query(text: str, cfg: EmbeddingSettings) -> bytes | None:
    """为单条查询生成归一化向量；未启用或请求异常时优雅降级返回 None。"""
    cleaned = text.strip()
    if not cfg.enabled or not cleaned:
        return None
    try:
        vectors = await embed_texts([cleaned], cfg)
        return vectors[0] if vectors else None
    except Exception as exc:
        logger.warning("查询向量化失败，自动降级为纯 FTS5 检索；原因：{}", error_reason(exc))
        return None


def cosine_top_k(
    query_vec: bytes,
    candidates: Sequence[tuple[int, bytes]],
    *,
    limit: int = 40,
    min_score: float = 0.25,
) -> list[tuple[int, float]]:
    """对已 L2 归一化的 float32 候选向量做矩阵点积，返回高分 rowid 列表。"""
    if not query_vec or not candidates or limit <= 0:
        return []
    query = np.frombuffer(query_vec, dtype=np.float32)
    dim = query.shape[0]
    if dim == 0:
        return []
    valid_ids: list[int] = []
    rows: list[np.ndarray[Any, Any]] = []
    # 仅纳入与当前查询维度一致的 float32 向量，兼容切换不同维度向量模型后的历史库。
    expected_bytes = dim * 4
    for rowid, raw in candidates:
        if len(raw) == expected_bytes:
            valid_ids.append(rowid)
            rows.append(np.frombuffer(raw, dtype=np.float32))
    if not rows:
        return []
    # 入库与查询向量均已做 L2 归一化，矩阵点积即余弦相似度。
    matrix = np.vstack(rows)
    scores = matrix @ query
    order = np.argsort(scores)[::-1][:limit]
    return [
        (valid_ids[int(idx)], float(scores[int(idx)]))
        for idx in order
        if float(scores[int(idx)]) >= min_score
    ]
