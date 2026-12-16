"""标准附件消息、临时编码及连续摘要索引回归。"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any
from types import SimpleNamespace

import pytest
from tests.conftest import workspace_backend
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain.agents.middleware.types import ToolCallRequest
from langgraph.types import Command

from app.agent.harness.context.messages import dump_messages, load_messages, snapshot_messages
from app.agent.harness.middleware.summary import BudgetedSummary
from app.agent.harness.middleware.filesystem import WorkspaceFilesystemMiddleware
from app.agent.runtime.contracts import ChatPrincipal
from app.agent.runtime.backend import build_backend
from app.agent.harness.context.tokens import estimate_context
from app.core.config import settings


def image_message(number: int) -> HumanMessage:
    """构造仅包含原件路径的标准图片消息。"""
    path = f"attachments/{number}.png"
    return HumanMessage(content=[
        {"type": "text", "text": "分析图片"},
        {"type": "image", "url": "/" + path, "mime_type": "image/png", "extras": {
            "attachment_id": str(number), "filename": f"{number}.png", "kind": "image",
            "stored": path, "mime": "image/png",
        }},
    ])








def test_token_estimation_ignores_internal_attachment_metadata() -> None:
    """附件元数据不计入供应商文本估算，图片直接跳过。"""
    message = image_message(1)
    details: dict[str, int] = {}
    first = estimate_context([message], details=details)
    message.content[1]["extras"]["filename"] = "很长的内部展示名称" * 1000
    assert estimate_context([message]) == first
    assert details["images"] == 1
    text_only = estimate_context([HumanMessage(content=message.content[0]["text"])])
    assert first["user"] == text_only["user"] + 1024
    historic = snapshot_messages([image_message(1)])
    assert estimate_context(historic, details=details)["user"] > 0


async def test_summary_cutoff_preserves_current_turn_interleaved_content(
    tmp_path: Path,
) -> None:
    """触发摘要时只压缩更早历史，完整保留本轮用户图文交错顺序。"""
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel

    backend = workspace_backend(tmp_path)
    middleware = BudgetedSummary(
        model=GenericFakeChatModel(messages=iter([])),
        backend=backend,
        budget=10000,
        trigger=("tokens", 1000),
        keep=("tokens", 5),
    )
    current = HumanMessage(content=[
        {"type": "text", "text": "前文问题"},
        image_message(13).content[1],
        {"type": "text", "text": "后文追问"},
        image_message(14).content[1],
    ])
    messages = [
        HumanMessage(content="第 1 轮历史"),
        AIMessage(content="第 1 轮回答"),
        current,
    ]
    cutoff = middleware._determine_cutoff_index(messages)
    assert cutoff == 2
    assert messages[cutoff:] == [current]


def test_text_estimates_survive_restore_and_skip_images(monkeypatch: pytest.MonkeyPatch) -> None:
    """跨轮恢复复用正文估值，变化消息和图片说明单独入账。"""
    from app.agent.harness.context import tokens
    from app.agent.harness.context.messages import project_reasoning
    messages = [HumanMessage(content="你好"), AIMessage(content="已经完成")]
    expected = tokens.estimate_context(messages)
    restored = load_messages(dump_messages(messages))
    original = tokens.estimate_text_tokens
    calls: list[str] = []

    def count(text: str) -> int:
        """记录真正执行逐字符估算的新增文本。"""
        calls.append(text)
        return original(text)

    monkeypatch.setattr(tokens, "estimate_text_tokens", count)
    assert tokens.estimate_context(restored) == expected
    assert calls == []
    restored[0] = restored[0].model_copy(update={"content": [
        {"type": "text", "text": "你好"},
        {"type": "image", "base64": "A" * 1_000_000, "mime_type": "image/png"},
    ]})
    assert tokens.estimate_context(restored, image_inputs=False) == expected
    assert tokens.estimate_context(restored, image_inputs=True)["user"] == expected["user"] + 1024
    assert "你好" in calls and all(len(text) < 100 for text in calls)
    calls.clear()
    restored.append(ToolMessage(content="图中是流程图", tool_call_id="review"))
    assert tokens.estimate_context(restored)["tool_results"] > 0
    assert "图中是流程图" in calls
    # 进入新轮清理思考字段时，正文估值继续复用。
    calls.clear()
    restored[1].additional_kwargs["reasoning_content"] = "内部推理"
    tokens.estimate_context(project_reasoning(restored, ""))
    assert "已经完成" not in calls


async def test_completed_snapshot_includes_reply_text(tmp_path: Path) -> None:
    """请求前估值与包含最终回答的快照估值分别对应各自消息。"""
    from app.agent.runtime.contracts import RunOutcome, StreamEvent
    from app.agent.runtime.stream import stream_graph
    question = HumanMessage(content="问题")
    answer = AIMessage(content="完整回答")
    before = estimate_context([question])
    before["system"] = 10
    before["tools"] = 20

    class SnapshotGraph:
        """只发出模型请求估值和完整状态的本地事件源。"""

        def get_graph(self) -> Any:
            """提供运行限制所需的节点数量。"""
            return SimpleNamespace(nodes={"model": None})

        async def astream(self, *args: Any, **kwargs: Any) -> Any:
            """模拟一次模型请求与成功后的最终消息快照。"""
            yield (), "custom", {"type": "context", "agent": "tutor", "call_id": "one",
                                  "context_tokens": sum(before.values()),
                                  "context_breakdown": before}
            yield (), "values", {"messages": [question, answer]}

    outputs = [item async for item in stream_graph(
        SnapshotGraph(), [question], principal=ChatPrincipal("u", "c", tmp_path, tmp_path / "memory"), cfg=settings,
    )]
    outcome = next(item for item in outputs if isinstance(item, RunOutcome))
    expected = estimate_context([question, answer])
    assert outcome.snapshot is not None
    assert outcome.snapshot.breakdown == expected
    assert outcome.snapshot.tokens == sum(expected.values())
    assert next(item.data for item in outputs if isinstance(item, StreamEvent) and item.name == "context")["context_tokens"] == sum(before.values())


def test_image_token_extension_receives_only_image_blocks() -> None:
    """图片按固定 1024 估值，base64 正文不按文本重复统计，纯文本能力不计视觉成本。"""
    from app.agent.harness.context import tokens
    block = {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "A" * 1000000}}
    assert tokens.estimate_image_tokens() == tokens.IMAGE_TOKEN_ESTIMATE == 1024
    baseline = tokens.count_context_tokens([HumanMessage(content="文字")])
    message = HumanMessage(content=[{"type": "text", "text": "文字"}, block])
    assert tokens.count_context_tokens([message]) == baseline + 1024
    assert tokens.count_context_tokens([message], image_inputs=False) == baseline




async def test_tool_clear_projects_history_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """一次工具裁剪判断只投影一次历史，低于阈值复用整个请求。"""
    from langchain.agents.middleware.types import ModelRequest, ModelResponse
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    import app.agent.harness.middleware.context as context

    calls = 0
    project = context.effective_messages

    def track(messages: list[Any], event: dict[str, Any] | None) -> list[Any]:
        """记录有效上下文的投影次数。"""
        nonlocal calls
        calls += 1
        return project(messages, event)

    monkeypatch.setattr(context, "effective_messages", track)
    messages = [HumanMessage(content="问题")]
    request = ModelRequest(model=GenericFakeChatModel(messages=iter([])), messages=messages,
                           tools=[], state={"messages": messages})

    async def receive(prepared: ModelRequest) -> ModelResponse:
        """低于裁剪阈值时输入对象应直接透传。"""
        assert prepared is request
        return ModelResponse(result=[])

    await context.ToolHistoryMiddleware(trigger=10000).awrap_model_call(request, receive)
    assert calls == 1




async def test_checkpoint_and_final_snapshot_tokens_exact_and_zero_vs_multi_image_estimate(
    tmp_path: Path,
) -> None:
    """验收 4：检查点与最终提交快照估值与重新加载独立全算严格一致；0 图与多图请求文本估值一致。"""
    from dataclasses import replace
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from langchain_core.messages import AIMessageChunk
    from langchain_core.outputs import ChatGenerationChunk
    from langchain_core.tools import tool
    from app.agent.runtime.contracts import AgentRunContext, RunCheckpoint, RunOutcome
    from app.agent.harness.context.tokens import TEXT_TOKEN_CACHE
    from app.agent.roles.tutor import build_tutor_agent
    from app.agent.runtime.stream import stream_graph

    skills = tmp_path / "skills"
    skills.mkdir()
    principal = ChatPrincipal("u", "c", tmp_path / "ws", tmp_path / "mem")
    principal.workspace_dir.mkdir(parents=True)
    principal.memory_dir.mkdir(parents=True)
    (principal.memory_dir / "AGENTS.md").write_text("学习者", encoding="utf-8")
    att_dir = principal.workspace_dir / "attachments"
    att_dir.mkdir()
    for idx in (1, 2, 3):
        (att_dir / f"img{idx}.png").write_bytes(f"IMAGE-BYTES-{idx}".encode() * 50)

    @tool
    async def quick_tool(x: str) -> str:
        """触发一次已配对工具检查点。"""
        return f"tool-result:{x}"

    class Scripted(GenericFakeChatModel):
        """产出一次工具调用与一次最终回答。"""

        script: list[AIMessage] = []

        def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
            """保持脚本模型不变。"""
            return self

        async def _astream(self, messages: list[Any], stop: Any = None, **kwargs: Any) -> Any:
            """流式输出既定回复。"""
            reply = self.script.pop(0)
            yield ChatGenerationChunk(
                message=AIMessageChunk(
                    content=reply.content,
                    tool_call_chunks=[
                        {"name": tc["name"], "args": json.dumps(tc["args"]), "id": tc["id"], "index": i}
                        for i, tc in enumerate(reply.tool_calls)
                    ] if reply.tool_calls else [],
                ),
                generation_info={"finish_reason": "tool_calls" if reply.tool_calls else "stop"},
            )

    def strip_token_caches(raw_msgs: list[dict[str, Any]]) -> list[Any]:
        """从序列化消息深拷贝并清除所有估值缓存以进行独立全量重算。"""
        reloaded = load_messages(json.loads(json.dumps(raw_msgs)))
        for m in reloaded:
            if TEXT_TOKEN_CACHE in m.response_metadata:
                m.response_metadata = {
                    k: v for k, v in m.response_metadata.items() if k != TEXT_TOKEN_CACHE
                }
        return reloaded

    def make_msg(num_images: int) -> HumanMessage:
        """构造相同文字附带不同数量图片的提问消息。"""
        blocks: list[dict[str, Any]] = [{"type": "text", "text": "同一段提问文字用于比较本地文本估值"}]
        for i in range(1, num_images + 1):
            blocks.append({
                "type": "image",
                "url": f"/attachments/img{i}.png",
                "mime_type": "image/png",
                "extras": {
                    "attachment_id": f"id-{i}", "filename": f"img{i}.png", "kind": "image",
                    "stored": f"attachments/img{i}.png", "mime": "image/png",
                    "block_index": i + 1, "image_index": i,
                },
            })
        return HumanMessage(id=f"u-{num_images}", content=blocks)

    cfg = replace(
        settings,
        skills_dir=skills,
        agent=replace(settings.agent, tutor_mcp_tools=("quick_tool",)),
    )

    request_estimates: dict[int, tuple[int, dict[str, int]]] = {}
    for count in (0, 1, 3):
        model = Scripted(
            messages=iter([]),
            script=[
                AIMessage(content="", tool_calls=[{"id": f"tc-{count}", "name": "quick_tool", "args": {"x": "ok"}}]),
                AIMessage(content="最终结论"),
            ],
        )
        graph = build_tutor_agent(model, AgentRunContext(principal=principal, cfg=cfg, mcp_tools=(quick_tool,)))
        checkpoints: list[RunCheckpoint] = []
        outcome: RunOutcome | None = None
        async for item in stream_graph(graph, [make_msg(count)], principal=principal, cfg=cfg):
            if isinstance(item, RunCheckpoint):
                checkpoints.append(item)
            elif isinstance(item, RunOutcome):
                outcome = item
        assert checkpoints and outcome is not None and outcome.status == "completed" and outcome.snapshot is not None
        # 检查点快照重新加载独立全算 == 检查点保存计数
        cp = checkpoints[-1]
        cp_recount = estimate_context(strip_token_caches(dump_messages(cp.snapshot.messages)))
        assert cp.snapshot.breakdown == cp_recount
        assert cp.snapshot.tokens == sum(cp_recount.values())
        # 最终提交快照重新加载独立全算 == 最终提交计数
        final_recount = estimate_context(strip_token_caches(dump_messages(outcome.snapshot.messages)))
        assert outcome.snapshot.breakdown == final_recount
        assert outcome.snapshot.tokens == sum(final_recount.values())
        # 记录首步请求（发往模型前的纯文本估算）：未插入身份说明前，0 图 / 1 图 / 3 图像素本身计零
        first_req = estimate_context([make_msg(count)], image_inputs=False)
        request_estimates[count] = (sum(first_req.values()), first_req)
        assert estimate_context([make_msg(count)]) == first_req or count > 0

    assert request_estimates[0] == request_estimates[1] == request_estimates[3]


