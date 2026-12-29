"""RAG 包导入边界、向量嵌入与重试、Chroma 入库检索及附件摘录回归测试。"""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.config import config as app_config
from app.rag import store
from app.rag.ingest import ingest_path, ingest_public
from app.storage.documents import read_document_excerpt

SERVER_DIR = Path(__file__).resolve().parents[1]


def test_rag_package_import_does_not_load_database_modules() -> None:
    """Agent 导入 RAG 工具与运行契约时不得带出 ORM 或数据库模块。"""
    code = (
        "import sys\n"
        "import app.agent.execution.contracts\n"
        "import app.agent.tools.knowledge_search\n"
        "assert 'app.models' not in sys.modules\n"
        "assert 'app.core.database' not in sys.modules\n"
    )
    subprocess.run([sys.executable, "-c", code], cwd=SERVER_DIR, check=True)


@pytest.mark.usefixtures("rag_embeddings")
def test_public_kb_index_builds_and_searches_manifest_corpus(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """公共知识库按清单读取语料、剥离文件头并生成可检索出处与固定版本链接。"""
    root = tmp_path / "public"
    corpus = root / "corpus"
    corpus.mkdir(parents=True)
    (corpus / "tcp.md").write_text(
        "---\ntitle: TCP\n---\n# 三次握手\n\nTCP 三次握手用于建立可靠连接。\n",
        encoding="utf-8",
    )
    (root / "manifest.json").write_text(
        json.dumps({"documents": [{
            "doc_id": "tcp", "path": "tcp.md",
            "title": "TCP 基础",
            "source_repo": "demo/repo",
            "source_path": "docs/tcp.md",
            "commit": "abc123",
            "license": "CC-BY-4.0",
        }]}),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        app_config,
        "settings",
        replace(app_config.settings, knowledge_base_dir=root),
    )
    assert ingest_public() == 1
    assert ingest_public() == 1
    hits = store.search("TCP 三次握手")
    assert len(hits) == 1
    assert hits[0]["filename"] == "TCP 基础"
    assert hits[0]["heading"] == "三次握手"
    assert "TCP 三次握手" in hits[0]["body"]
    assert hits[0]["url"] == "https://github.com/demo/repo/blob/abc123/docs/tcp.md"
    assert hits[0]["license"] == "CC-BY-4.0"

    for owner in ("alice", "bob"):
        store.write_chunks(store.document_rows("TCP 课堂笔记", {
            "source_type": "personal", "user_id": owner, "document_id": owner,
            "filename": f"{owner}.md",
        }))
    assert {hit["filename"] for hit in store.search("TCP", user_id="alice")} == {
        "TCP 基础", "alice.md",
    }
    store.delete_chunks(document_id="alice")
    assert {hit["filename"] for hit in store.search("TCP", user_id="alice")} == {"TCP 基础"}

    (root / "manifest.json").write_text('{"documents":[]}', encoding="utf-8")
    assert ingest_public() == 0
    assert store.search("TCP") == []


@pytest.mark.usefixtures("rag_embeddings")
def test_ingest_path_reads_splits_embeds_and_updates_local_files(tmp_path: Path) -> None:
    """支持直接传入本地文件或目录，完成读取、切分、嵌入写入与再次入库时旧片段清理。"""
    docs_dir = tmp_path / "docs"
    docs_dir.mkdir()
    md = docs_dir / "network.md"
    md.write_text(
        "---\ntitle: Net\n---\n# 握手\n\nTCP 三次握手。\n\n## 挥手\n\nTCP 四次挥手。\n",
        encoding="utf-8",
    )
    (docs_dir / "ignore.png").write_bytes(b"\x89PNG\r\n")

    assert ingest_path(docs_dir) == 2
    hits = store.search("TCP 三次握手", scope="public")
    assert len(hits) == 2
    assert {hit["heading"] for hit in hits} == {"握手", "挥手"}

    # 文件缩减后再次入库应清理多余旧片段
    md.write_text("# 握手\n\n仅保留 TCP 三次握手。\n", encoding="utf-8")
    assert ingest_path(md) == 1
    hits_after = store.search("TCP", scope="public")
    assert len(hits_after) == 1
    assert hits_after[0]["heading"] == "握手"


@pytest.mark.usefixtures("rag_embeddings")
def test_write_chunks_keeps_vectors_aligned_across_concurrent_batches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """并发批次嵌入后仍按片段顺序写入，每个片段使用自身向量。"""
    isolated = replace(
        app_config.settings,
        rag=replace(app_config.settings.rag, batch_size=2),
    )
    monkeypatch.setattr(app_config, "settings", isolated)
    rows = [
        (
            f"id:{i}",
            f"{'TCP' if i % 2 == 0 else 'OTHER'} content {i}",
            {
                "source_type": "public",
                "document_id": f"doc-{i}",
                "filename": f"{i}.md",
                "heading": "H",
            },
        )
        for i in range(5)
    ]
    assert store.write_chunks(rows) == 5
    stored = store.collection().get(where={"source_type": "public"}, include=["metadatas", "embeddings"])
    by_doc = {
        meta["document_id"]: list(vector)
        for meta, vector in zip(stored["metadatas"], stored["embeddings"])
    }
    for i in range(5):
        expected = 1.0 if i % 2 == 0 else 0.0
        assert by_doc[f"doc-{i}"][0] == pytest.approx(expected)


def test_embed_validates_config_key_and_retries_transient_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """嵌入接口对空列表短路、缺 rag.api_key 报错，并在瞬态 429/网络异常时退避重试。"""
    assert store.embed([]) == []

    empty_cfg = replace(
        app_config.settings, rag=replace(app_config.settings.rag, api_key=""),
    )
    monkeypatch.setattr(app_config, "settings", empty_cfg)
    with pytest.raises(ValueError, match="rag\\.api_key"):
        store.embed(["hello"])

    keyed_cfg = replace(
        app_config.settings, rag=replace(app_config.settings.rag, api_key="test-key"),
    )
    monkeypatch.setattr(app_config, "settings", keyed_cfg)
    monkeypatch.setattr("app.rag.store.time.sleep", lambda _sec: None)

    calls = 0

    def fake_post(url: str, **kwargs: Any) -> httpx.Response:
        """前两次模拟瞬态故障，第三次返回乱序但完整的嵌入结果。"""
        nonlocal calls
        calls += 1
        req = httpx.Request("POST", url)
        if calls == 1:
            return httpx.Response(429, request=req)
        if calls == 2:
            raise httpx.ConnectError("temporary network failure", request=req)
        assert kwargs["headers"]["Authorization"] == "Bearer test-key"
        return httpx.Response(
            200,
            request=req,
            json={"data": [{"index": 1, "embedding": [0.0, 1.0]}, {"index": 0, "embedding": [1.0, 0.0]}]},
        )

    class _FakeClient:
        def post(self, url: str, **kwargs: Any) -> httpx.Response:
            return fake_post(url, **kwargs)

    monkeypatch.setattr(store, "_http_client", lambda: _FakeClient())
    assert store.embed(["first", "second"]) == [[1.0, 0.0], [0.0, 1.0]]
    assert calls == 3


def test_attachment_excerpt_keeps_working_after_document_split(tmp_path: Path) -> None:
    """移除 RAG 专用分块函数后，附件仍可按问题从共享文档工具提取相关摘录。"""
    path = tmp_path / "long.md"
    path.write_text("# 并发\n\n" + "互斥锁用于保护共享状态。" * 30, encoding="utf-8")
    excerpt = read_document_excerpt(path, "互斥锁", 120)
    assert "互斥锁" in excerpt
    assert len(excerpt) <= 120
