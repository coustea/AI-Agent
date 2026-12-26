"""单例工具请求作用域、并发隔离与角色路径限制回归测试。"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from langchain_core.messages import AIMessage
from langchain_core.tools import ToolException

from app.agent.execution.contracts import AgentRunContext, ChatPrincipal, tool_scope
from app.agent.tools.attachments import list_attachments
from app.agent.tools.knowledge_search import search_knowledge
from app.agent.tools.vision import review
from app.chat_records import AttachmentRecord, MessageHistory, MessageRow
from app.core.config import settings
from tests.token_support import make_runtime
from app.rag import store


def _run_ctx(
    tmp_path: Path,
    *,
    user_id: str,
    history: MessageHistory | None = None,
) -> AgentRunContext:
    """构造隔离测试用户工作区的受信运行上下文。"""
    workspace = tmp_path / user_id
    return AgentRunContext(
        principal=ChatPrincipal(user_id, "conversation", workspace, tmp_path / "memory"),
        cfg=replace(settings, skills_dir=tmp_path / "skills", personal_kb_dir=tmp_path / "personal"),
        history=history,
    )


@pytest.mark.usefixtures("rag_embeddings")
async def test_singleton_tools_isolate_concurrent_request_contexts(tmp_path: Path) -> None:
    """并发运行各自绑定用户作用域，单例附件与个人知识库工具不会串用他人数据。"""

    def history_for(owner: str) -> MessageHistory:
        attachment_id = f"{owner}-doc"
        return MessageHistory(
            messages=(MessageRow(
                id=1, turn_id=1, role="user",
                content_blocks=({"type": "file", "attachment_id": attachment_id},),
            ),),
            attachments={
                attachment_id: AttachmentRecord(
                    id=attachment_id,
                    filename=f"{owner}.md",
                    kind="text",
                    mime="text/markdown",
                    size=0,
                    stored=f"attachments/{owner}.md",
                ),
            },
            turn_id=1,
        )

    for owner in ("alice", "bob"):
        rows = store.document_rows("私人笔记", {
            "source_type": "personal", "user_id": owner,
            "document_id": owner, "filename": f"{owner}.md",
        })
        store.write_chunks(rows)

    async def call_attachments(user_id: str) -> list[dict[str, Any]]:
        run_ctx = _run_ctx(tmp_path, user_id=user_id, history=history_for(user_id))
        with tool_scope("tutor", run_ctx):
            await asyncio.sleep(0)
            result = json.loads(await list_attachments.ainvoke({}))
            assert isinstance(result, list)
            return result

    async def call_personal_kb(user_id: str) -> str:
        run_ctx = _run_ctx(tmp_path, user_id=user_id)
        with tool_scope("explorer", run_ctx):
            await asyncio.sleep(0)
            result = await search_knowledge.ainvoke({"query": "概念", "scope": "personal"})
            assert isinstance(result, str)
            return result

    attachment_results = await asyncio.gather(
        call_attachments("alice"),
        call_attachments("bob"),
    )
    assert [result[0]["attachment_id"] for result in attachment_results] == ["alice-doc", "bob-doc"]
    assert [len(result) for result in attachment_results] == [1, 1]
    kb_results = await asyncio.gather(call_personal_kb("alice"), call_personal_kb("bob"))
    assert "alice.md" in kb_results[0] and "bob.md" not in kb_results[0]
    assert "bob.md" in kb_results[1] and "alice.md" not in kb_results[1]


async def test_personal_search_requires_user_identity() -> None:
    with pytest.raises(ToolException, match="需要当前用户身份"):
        await search_knowledge.ainvoke({"query": "概念", "scope": "personal"})


async def test_review_local_path_respects_role_mounts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """review 仅解析当前角色授权目录：Tutor 可读 /memory，Explorer 被拒绝且宿主绝对路径不可逃逸。"""
    memory = tmp_path / "memory"
    memory.mkdir()
    (memory / "picture.png").write_bytes(b"image")
    outside = tmp_path / "secret.png"
    outside.write_bytes(b"secret")

    invoke = AsyncMock(return_value=AIMessage(content="图片内容"))
    monkeypatch.setattr(
        "app.agent.tools.vision.create_model",
        Mock(return_value=SimpleNamespace(ainvoke=invoke)),
    )
    run_ctx = _run_ctx(tmp_path, user_id="alice")
    runtime = make_runtime(model="test/model")
    run_ctx = replace(run_ctx, runtime=runtime)

    with tool_scope("tutor", run_ctx):
        assert await review.ainvoke({"url": "/memory/picture.png", "prompt": "看图"}) == "图片内容"
    with tool_scope("explorer", run_ctx):
        with pytest.raises(ToolException, match="图片分析失败"):
            await review.ainvoke({"url": "/memory/picture.png", "prompt": "看图"})
        with pytest.raises(ToolException, match="图片分析失败"):
            await review.ainvoke({"url": str(outside), "prompt": "看图"})
    assert invoke.await_count == 1
