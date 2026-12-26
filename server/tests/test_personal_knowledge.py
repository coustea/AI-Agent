"""验证个人知识库 CRUD、跨用户隔离、Chroma 向量检索及 Agent 跨会话调用。"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from app.agent.roles.tutor import TutorAgent
from app.core.config import settings
from app.storage.documents import split_document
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


@pytest.mark.usefixtures("test_engine", "rag_embeddings")
async def test_personal_knowledge_api_crud_and_isolation(
    tmp_path: Path, temp_roots: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证个人知识库 REST CRUD、多篇自由入库与多用户严格数据隔离。"""
    cfg = replace(
        settings,
        skills_dir=tmp_path / "skills",
    )
    cfg.skills_dir.mkdir()
    monkeypatch.setattr("app.agent.roles.tutor.create_model", lambda *_args, **_kwargs: None)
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

        # 删除后其片段消失，集合中的另一份文档仍可检索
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
        assert [hit["filename"] for hit in hits_after] == ["second.md"]
        assert (await client.delete(f"/api/v1/knowledge-bases/{cid}", headers=headers_a)).status_code == 200
        empty = await client.post(
            "/api/v1/knowledge-bases/search", headers=headers_a, json={"query": "银行家算法"},
        )
        assert empty.json()["data"] == []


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


@pytest.mark.usefixtures("test_engine", "rag_embeddings")
async def test_tutor_searches_personal_kb_across_conversations(
    tmp_path: Path, temp_roots: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """上传至个人知识库的讲义可在全新空白会话中被 Tutor 检索并在 SSE 与历史中保留个人出处。"""
    cfg = replace(
        settings,
        skills_dir=tmp_path / "skills",
        knowledge_base_dir=tmp_path / "empty-public-kb",
        search=replace(settings.search, api_key=""),
    )
    cfg.skills_dir.mkdir()
    monkeypatch.setattr("app.agent.roles.tutor.create_model", lambda *_args, **_kwargs: _PersonalKBModel())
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
            json={"action": "send", "content": [{"type": "text", "text": "查一下我讲义里的 Raft 选举超时"}], "reasoning": "off"},
        )
        assert resp.status_code == 200
        events = parse_sse(resp.text)
        assert "event: end" in resp.text and '"status": "completed"' in resp.text
        tool_done = [
            data for name, data in events
            if name == "progress" and data["phase"] == "tool" and data["state"] == "completed"
        ]
        assert tool_done and tool_done[0]["sources"][0]["source_type"] == "personal"
        assert tool_done[0]["sources"][0]["license"] == ""
        assert tool_done[0]["sources"][0]["title"] == "raft-notes.md"
        assert tool_done[0]["sources"][0]["collection_name"] == "分布式系统"


def test_split_document_keeps_heading_out_of_body() -> None:
    """章节标题只作为 heading 保存，正文与摘录不会重复标题。"""
    chunks = split_document("# 标题\n\n正文\n\n## 小节\n\n细节")
    assert [(chunk.heading, chunk.body) for chunk in chunks] == [
        ("标题", "正文"),
        ("小节", "细节"),
    ]


def test_explorer_agent_registers_search_knowledge_tool(tmp_path: Path) -> None:
    """验证 Explorer 子智能体同样挂载 search_knowledge 知识库检索工具。"""
    from app.agent.execution.contracts import AgentRunContext, ChatPrincipal
    from app.agent.roles.explorer import build_explorer_agent

    cfg = replace(settings, skills_dir=tmp_path / "skills")
    cfg.skills_dir.mkdir()
    run_ctx = AgentRunContext(
        principal=ChatPrincipal("u", "c", tmp_path / "ws", tmp_path / "mem"),
        cfg=cfg,
    )
    spec = build_explorer_agent(_PersonalKBModel(), run_ctx)
    assert "search_knowledge" in {tool.name for tool in spec["tools"]}


@pytest.mark.usefixtures("rag_embeddings")
async def test_explorer_agent_executes_search_knowledge_tool(tmp_path: Path) -> None:
    """验证 Explorer 子智能体在完整中间件栈下可执行 search_knowledge 并返回来源元数据。"""
    from langchain.agents import create_agent
    from langchain_core.messages import HumanMessage

    from app.agent.execution.contracts import AgentRunContext, ChatPrincipal, LiveEvent, RunResult
    from app.agent.execution.stream import stream_graph
    from app.agent.roles.explorer import build_explorer_agent
    from app.rag import store

    store.write_chunks(store.document_rows(
        "# Raft 讲义\n\nRaft 领导者选举超时时间推荐设置为 150ms 至 300ms。\n",
        {
            "source_type": "personal",
            "user_id": "explorer-user",
            "collection_id": "col-1",
            "collection_name": "分布式系统",
            "document_id": "doc-1",
            "filename": "raft-notes.md",
        },
    ))

    cfg = replace(settings, skills_dir=tmp_path / "skills")
    cfg.skills_dir.mkdir()
    principal = ChatPrincipal("explorer-user", "conv-1", tmp_path / "ws", tmp_path / "mem")
    principal.workspace_dir.mkdir(parents=True)
    principal.memory_dir.mkdir(parents=True)
    run_ctx = AgentRunContext(principal=principal, cfg=cfg)
    spec = build_explorer_agent(_PersonalKBModel(), run_ctx)
    graph = create_agent(
        model=spec["model"],
        tools=spec["tools"],
        middleware=spec["middleware"],
        name=spec["name"],
        system_prompt=spec["system_prompt"],
        context_schema=ChatPrincipal,
    )

    outputs = [
        output async for output in stream_graph(
            graph,
            [HumanMessage(content="检索 Raft 选举超时")],
            principal=principal,
            cfg=cfg,
        )
    ]
    tool_events = [
        out.data for out in outputs
        if isinstance(out, LiveEvent)
        and out.name == "progress"
        and out.data.get("phase") == "tool"
        and out.data.get("name") == "search_knowledge"
        and out.data.get("state") == "completed"
    ]
    assert tool_events and tool_events[0]["sources"][0]["title"] == "raft-notes.md"
    assert any(isinstance(out, RunResult) and out.status == "completed" for out in outputs)
