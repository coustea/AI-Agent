"""验证个人知识库 CRUD、跨用户隔离、FTS5/向量 RRF 混合检索及 Agent 跨会话调用。"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import numpy as np
import pytest
from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from app.agent.roles.tutor import TutorAgent
from app.core.config import EmbeddingSettings, settings
from app.storage.documents import extract_knowledge_chunks
from app.storage.personal_kb import (
    search_personal_knowledge_index,
    upsert_personal_document,
)
from tests.conftest import make_test_client, run_to_end
from tests.test_chat_api_sse import parse_sse
from tests.test_file_writing import call


async def _auth_headers(client: Any, email: str) -> dict[str, str]:
    """按指定邮箱注册独立测试用户并返回 Bearer 鉴权请求头。"""
    resp = await client.post(
        "/api/v1/auth/register",
        json={"username": email.split("@", 1)[0], "email": email, "password": "password123"},
    )
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['data']['token']}"}


def _unit_vec(values: list[float]) -> bytes:
    """构造单位长度 float32 测试向量字节串。"""
    arr = np.asarray(values, dtype=np.float32)
    arr = arr / float(np.linalg.norm(arr))
    return arr.tobytes()


def test_personal_knowledge_hybrid_rrf_recalls_semantic_match(tmp_path: Path) -> None:
    """FTS5 与向量 RRF 混合检索可在无字面重叠时凭借语义向量召回目标片段，无向量时降级纯 FTS5。"""
    index_path = tmp_path / "index.sqlite3"
    doc_a = extract_knowledge_chunks("# 事务隔离\n\nInnoDB 通过 MVCC 和 ReadView 避免不可重复读。")
    doc_b = extract_knowledge_chunks("# 内存分页\n\n多级页表将虚拟地址拆分为页目录索引与页内偏移。")
    upsert_personal_document(
        index_path,
        collection_id="col-1",
        collection_name="数据库课程",
        document_id="doc-a",
        filename="mysql.md",
        chunks=doc_a,
        vectors=[_unit_vec([1.0, 0.0, 0.0, 0.0])],
    )
    upsert_personal_document(
        index_path,
        collection_id="col-1",
        collection_name="操作系统",
        document_id="doc-b",
        filename="os.md",
        chunks=doc_b,
        vectors=[_unit_vec([0.0, 1.0, 0.0, 0.0])],
    )

    # 1. 无向量降级：纯 FTS5 精确召回
    lexical_hits = search_personal_knowledge_index(index_path, "ReadView 隔离", query_vector=None, limit=3)
    assert lexical_hits and lexical_hits[0].document_id == "doc-a"

    # 2. 纯语义改写（无共同词元）+ 向量查询：RRF 仍能召回 doc-b
    semantic_hits = search_personal_knowledge_index(
        index_path,
        "virtual address translation hierarchy",
        query_vector=_unit_vec([0.0, 0.99, 0.1, 0.0]),
        limit=3,
    )
    assert semantic_hits and semantic_hits[0].document_id == "doc-b"


@pytest.mark.usefixtures("test_engine")
async def test_personal_knowledge_api_crud_and_isolation(
    tmp_path: Path, temp_roots: tuple[Path, Path],
) -> None:
    """验证个人知识库 REST CRUD、多篇自由入库与多用户严格数据隔离。"""
    cfg = replace(
        settings,
        skills_dir=tmp_path / "skills",
        agent=replace(settings.agent, embedding=EmbeddingSettings()),
    )
    cfg.skills_dir.mkdir()
    with patch("app.agent.roles.tutor.build_chat_model", return_value=None):
        agent = TutorAgent(cfg=cfg)

    async with make_test_client(agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1]) as client:
        headers_a = await _auth_headers(client, "alice@edu.test")
        headers_b = await _auth_headers(client, "bob@edu.test")

        # 创建集合
        col = (await client.post(
            "/api/v1/knowledge-bases",
            headers=headers_a,
            json={"name": "操作系统 408", "description": "王道讲义整理"},
        )).json()["data"]
        cid = col["id"]

        # 上传 Markdown 文档成功并入库索引
        md_bytes = "# 银行家算法\n\n安全序列是指系统按此顺序分配资源不会发生死锁。\n".encode("utf-8")
        uploaded = await client.post(
            f"/api/v1/knowledge-bases/{cid}/documents",
            headers=headers_a,
            files={"file": ("banker.md", md_bytes, "text/markdown")},
        )
        assert uploaded.status_code == 200
        doc = uploaded.json()["data"]
        assert doc["status"] == "ready" and doc["chunk_count"] >= 1

        # 连续上传多篇文档不受人工文档数配额拦截，且概览准确反映总数
        second = await client.post(
            f"/api/v1/knowledge-bases/{cid}/documents",
            headers=headers_a,
            files={"file": ("second.md", b"# Second\n\ncontent\n", "text/markdown")},
        )
        assert second.status_code == 200
        overview = (await client.get("/api/v1/knowledge-bases", headers=headers_a)).json()["data"]
        assert overview["total_docs"] == 2

        # 用户 A 检索命中；用户 B 访问集合返回 404 且检索为空
        hits_a = (await client.post(
            "/api/v1/knowledge-bases/search",
            headers=headers_a,
            json={"query": "银行家算法 安全序列"},
        )).json()["data"]
        assert hits_a and hits_a[0]["filename"] == "banker.md"

        forbidden = await client.get(f"/api/v1/knowledge-bases/{cid}/documents", headers=headers_b)
        assert forbidden.status_code == 404
        hits_b = (await client.post(
            "/api/v1/knowledge-bases/search",
            headers=headers_b,
            json={"query": "银行家算法 安全序列"},
        )).json()["data"]
        assert hits_b == []

        # 删除文档后检索为空
        deleted = await client.delete(
            f"/api/v1/knowledge-bases/{cid}/documents/{doc['id']}",
            headers=headers_a,
        )
        assert deleted.status_code == 200
        hits_after = (await client.post(
            "/api/v1/knowledge-bases/search",
            headers=headers_a,
            json={"query": "银行家算法"},
        )).json()["data"]
        assert hits_after == []


class _PersonalKBModel(BaseChatModel):
    """触发 Tutor 调用个人知识库检索并在回答中引用检索结果。"""

    @property
    def _llm_type(self) -> str:
        """标识离线个人知识库测试模型。"""
        return "personal-kb-test"

    def bind_tools(self, tools: Any, **kwargs: Any) -> BaseChatModel:
        """确认 search_knowledge 工具已注册。"""
        assert "search_knowledge" in {tool.name for tool in tools}
        return self

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        """首轮检索个人知识库，次轮结合检索正文输出结论。"""
        reply = next((m for m in reversed(messages) if isinstance(m, ToolMessage)), None)
        if reply is None:
            msg: BaseMessage = call("search_knowledge", {"query": "Raft 领导者选举超时", "scope": "personal"}, "kb-1")
        else:
            assert "150ms 至 300ms" in str(reply.content)
            msg = AIMessage(content="根据你的个人讲义，Raft 选举超时通常设定为 150ms 至 300ms。")
        return ChatResult(generations=[ChatGeneration(message=msg)])


@pytest.mark.usefixtures("test_engine")
async def test_tutor_searches_personal_kb_across_conversations(
    tmp_path: Path, temp_roots: tuple[Path, Path],
) -> None:
    """上传至个人知识库的讲义可在全新空白会话中被 Tutor 检索并在 SSE 与历史中保留个人出处。"""
    cfg = replace(
        settings,
        skills_dir=tmp_path / "skills",
        knowledge_base_dir=tmp_path / "empty-public-kb",
        search=replace(settings.search, api_key=""),
        agent=replace(settings.agent, embedding=EmbeddingSettings()),
    )
    cfg.skills_dir.mkdir()
    with patch("app.agent.roles.tutor.build_chat_model", return_value=_PersonalKBModel()):
        agent = TutorAgent(cfg=cfg)

    async with make_test_client(agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1]) as client:
        headers = await _auth_headers(client, "student@edu.test")
        col_id = (await client.post(
            "/api/v1/knowledge-bases",
            headers=headers,
            json={"name": "分布式系统"},
        )).json()["data"]["id"]
        note = "# Raft 讲义\n\nRaft 领导者选举超时时间推荐设置为 150ms 至 300ms，以远大于单次广播耗时。\n".encode("utf-8")
        up = await client.post(
            f"/api/v1/knowledge-bases/{col_id}/documents",
            headers=headers,
            files={"file": ("raft-notes.md", note, "text/markdown")},
        )
        assert up.status_code == 200 and up.json()["data"]["status"] == "ready"

        # 开启全新会话提问（会话内无任何附件）
        conv_id = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        resp = await run_to_end(
            client,
            f"/api/v1/conversations/{conv_id}/runs",
            headers=headers,
            json={"action": "send", "content": [{"type": "text", "text": "查一下我讲义里的 Raft 选举超时"}]},
        )
        assert resp.status_code == 200
        events = parse_sse(resp.text)
        assert events[-1][0] == "done" and events[-1][1]["status"] == "completed"
        tool_done = [
            data for name, data in events
            if name == "progress" and data["phase"] == "tool" and data["state"] == "completed"
        ]
        assert tool_done and tool_done[0]["sources"][0]["source_type"] == "personal"
        assert tool_done[0]["sources"][0]["title"] == "raft-notes.md"
        assert tool_done[0]["sources"][0]["collection_name"] == "分布式系统"


def test_personal_kb_single_char_cjk_search(tmp_path: Path) -> None:
    """个人知识库单字中文查询（如“锁”“树”）可正常命中且只读检索不报错。"""
    index_path = tmp_path / "single_cjk.sqlite3"
    chunks = extract_knowledge_chunks("# 并发基础\n\n互斥锁与红黑树是高频基础概念。\n")
    upsert_personal_document(
        index_path,
        collection_id="c1",
        collection_name="并发笔记",
        document_id="d1",
        filename="notes.md",
        chunks=chunks,
    )
    hits_lock = search_personal_knowledge_index(index_path, "锁", limit=3)
    hits_tree = search_personal_knowledge_index(index_path, "树", limit=3)
    assert hits_lock and "互斥锁" in hits_lock[0].body
    assert hits_tree and "红黑树" in hits_tree[0].body
