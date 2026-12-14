"""通过真实对话接口验证 Tutor 与 Explorer 的知识检索、引用传递和历史回放。"""

from __future__ import annotations

import os
import re
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from app.agent.roles.tutor import TutorAgent
from app.core.config import VisionSettings, settings
from knowledge_base.sync import SourceSpec, _process_source, write_manifest
from tests.conftest import make_test_client, run_to_end
from tests.test_chat_api_sse import login, parse_sse
from tests.test_file_writing import call


class KnowledgeModel(BaseChatModel):
    """只编排调用顺序，引用和结论均从实际工具回执取得。"""

    @property
    def _llm_type(self) -> str:
        """标识离线测试模型。"""
        return "knowledge-test"

    def bind_tools(self, tools: Any, **kwargs: Any) -> BaseChatModel:
        """检查当前角色实际向模型暴露了检索工具。"""
        assert "search_knowledge" in {tool.name for tool in tools}
        return self

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        """依据当前问题和实际检索或委派结果生成下一步。"""
        question = next(str(m.content) for m in messages if isinstance(m, HumanMessage))
        reply = next((m for m in reversed(messages) if isinstance(m, ToolMessage)), None)
        if reply is None and "请委派" in question:
            answer = call("task", {"subagent_type": "explorer", "description": "核实二分查找的前提"}, "lookup")
        elif reply is None:
            answer = call("search_knowledge", {"query": "二分查找"}, "search")
        elif reply.name == "task":
            answer = AIMessage(content=f"核查结果：{reply.content}")
        else:
            evidence = str(reply.content)
            source = re.search(r"https://github\.com/[^\s)\]]+\.md", evidence)
            fact = re.search(r"二分查找[^。\n]*有序[^。\n]*。", evidence)
            assert source and fact, evidence
            answer = AIMessage(content=f"{fact.group()}[参考资料]({source.group()})")
        return ChatResult(generations=[ChatGeneration(message=answer)])


@pytest.mark.usefixtures("test_engine")
@pytest.mark.parametrize("delegate", [False, True], ids=["tutor", "explorer"])
async def test_knowledge_citations_survive_sse_and_history(
    tmp_path: Path,
    temp_roots: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    delegate: bool,
) -> None:
    """用同步脚本生成小型真实语料，验证检索角色、最终引用及重新加载的工具历史。"""
    root = tmp_path / "knowledge_base"
    source_path = tmp_path / "binary.md"
    fact = "二分查找要求输入序列有序。"
    source_path.write_text(f"# 二分查找\n\n{fact}\n", encoding="utf-8")
    commit = "a" * 40
    spec = SourceSpec(
        id="guide", repo="owner/repo", branch="main", domain="01_dsa", subject="算法",
        format="markdown", license="MIT", sparse_paths=(source_path.name,), min_body_chars=1,
    )
    docs, skipped = _process_source(spec, tmp_path, commit, root / "corpus")
    write_manifest(root / "corpus", root / "manifest.json", docs, {spec.id: skipped})
    cfg = replace(
        settings, knowledge_base_dir=root, skills_dir=tmp_path / "skills",
        search=replace(settings.search, api_key=""),
    )
    cfg.skills_dir.mkdir()
    monkeypatch.setattr("app.agent.tools.search.settings", cfg)
    with patch("app.agent.roles.tutor.build_chat_model", return_value=KnowledgeModel()):
        agent = TutorAgent(cfg=cfg)

    async with make_test_client(agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1]) as client:
        headers = await login(client)
        conversation = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        url = f"/api/v1/conversations/{conversation}"
        question = "请委派核实二分查找的前提" if delegate else "二分查找的前提是什么？"
        response = await run_to_end(
            client, url + "/runs", headers=headers,
            json={"action": "send", "content": [{"type": "text", "text": question}]},
        )
        assert response.status_code == 200
        events = parse_sse(response.text)
        assert events[-1][0] == "done" and events[-1][1]["status"] == "completed", events[-2:]
        rows = (await client.get(url + "/messages", headers=headers)).json()["data"]

    assert [row["role"] for row in rows] == ["user", "assistant"]
    answer = "".join(data["text"] for name, data in events if name == "message")
    link = f"https://github.com/owner/repo/blob/{commit}/binary.md"
    assert fact in answer and f"[参考资料]({link})" in answer
    assert rows[-1]["content"] == [{"type": "text", "text": answer}]
    completed = [
        data for name, data in events
        if name == "progress" and data["phase"] == "tool" and data["state"] == "completed"
    ]
    calls = [(step["agent"], step["name"]) for step in completed]
    if delegate:
        assert calls == [("explorer", "search_knowledge"), ("tutor", "task")]
    else:
        assert calls == [("tutor", "search_knowledge")]
    [source] = completed[0]["sources"]
    assert set(source) == {"title", "heading", "url", "license"}
    assert source["url"] == link
    assert source["title"] == "二分查找"
    assert source["license"] == "MIT"
    restored = [
        event["data"]["sources"] for event in rows[-1]["events"]
        if event["name"] == "progress" and "sources" in event["data"]
    ]
    assert restored == [[source]]


@pytest.mark.skipif(os.getenv("RUN_KNOWLEDGE_LIVE") != "1", reason="需显式启用真实模型与本地语料")
@pytest.mark.usefixtures("test_engine")
async def test_live_knowledge_answer(tmp_path: Path, temp_roots: tuple[Path, Path]) -> None:
    """用真实供应商回答公开样题，校验回答引用来自当次工具，并能从对话历史恢复。"""
    skills = tmp_path / "skills"
    skills.mkdir()
    cfg = replace(
        settings, skills_dir=skills, search=replace(settings.search, api_key=""),
        agent=replace(
            settings.agent, vision=VisionSettings(),
            llm=replace(settings.agent.llm, timeout=60, max_output_tokens=1200),
            execution=replace(
                settings.agent.execution, model_retries=0,
                max_model_calls=4, subagent_max_model_calls=2,
            ),
        ),
    )
    agent = TutorAgent(cfg=cfg)
    async with make_test_client(agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1]) as client:
        headers = await login(client)
        cid = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        question = "只查本地知识库，举一个例子说明二分查找对输入顺序有什么要求。限 150 字，附原文链接。"
        response = await run_to_end(
            client, f"/api/v1/conversations/{cid}/runs", headers=headers,
            json={"action": "send", "content": [{"type": "text", "text": question}]},
        )
        events = parse_sse(response.text)
        assert events[-1][0] == "done" and events[-1][1]["status"] == "completed", events[-2:]
        rows = (await client.get(f"/api/v1/conversations/{cid}/messages", headers=headers)).json()["data"]

    links = {
        source["url"] for name, data in events if name == "progress"
        for source in data.get("sources", [])
    }
    answer = rows[-1]["content"][0]["text"]
    assert "有序" in answer or "排序" in answer
    assert any(link in answer for link in links)
    assert any(event["data"].get("sources") for event in rows[-1]["events"])
