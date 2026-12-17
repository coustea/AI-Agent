"""标准附件消息、临时编码及连续摘要索引回归。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from app.agent.harness.context.messages import (
    dump_messages,
    load_messages,
    project_reasoning,
    snapshot_messages,
)
from app.agent.harness.middleware.summary import BudgetedSummary
from app.agent.runtime.contracts import ChatPrincipal, RunOutcome, RunCheckpoint, StreamEvent
from app.agent.runtime.backend import build_backend
from app.agent.runtime.model_gate import ModelRuntime, set_default_model_runtime
from app.agent.runtime.stream import stream_graph
from tests.conftest import workspace_backend
from tests.token_support import FakeTokenClient, make_runtime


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


async def test_token_estimation_ignores_internal_attachment_metadata() -> None:
    """附件元数据不进入序列化，图片由 ModelGate 按固定口径估算。"""
    runtime = make_runtime(supports_vision=True)
    message = image_message(1)
    first = await runtime.tokenize_context([message])
    message.content[1]["extras"]["filename"] = "很长的内部展示名称" * 1000
    second = await runtime.tokenize_context([message])
    assert second.breakdown == first.breakdown
    text_only = await runtime.tokenize_context([HumanMessage(content=message.content[0]["text"])])
    assert first.breakdown["user"] == text_only.breakdown["user"] + 1024
    assert first.media_images == 1
    historic = snapshot_messages([image_message(1)])
    assert (await runtime.tokenize_context(historic)).breakdown["user"] > 0


async def test_summary_cutoff_preserves_current_turn_interleaved_content(
    tmp_path: Path,
) -> None:
    """触发摘要时只压缩更早历史，完整保留本轮用户图文交错顺序。"""
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel

    backend = workspace_backend(tmp_path)
    runtime = make_runtime()
    middleware = BudgetedSummary(
        model=GenericFakeChatModel(messages=iter([])),
        backend=backend,
        budget=10000,
        runtime=runtime,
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
        HumanMessage(content="第 1 轮历史" * 200),
        AIMessage(content="第 1 轮回答" * 200),
        current,
    ]
    _, message_tokens = await runtime.tokenize_messages(messages)
    cutoff = middleware._base_cutoff_with_counts(messages, message_tokens)
    assert cutoff == 2
    assert messages[cutoff:] == [current]


async def test_text_estimates_route_through_model_gate_and_cache() -> None:
    """相同上下文复用 ModelGate 批量估算结果；新增消息或图片时重新估算。"""
    runtime = make_runtime(supports_vision=True)
    client = runtime.client
    assert isinstance(client, FakeTokenClient)
    messages = [HumanMessage(content="你好"), AIMessage(content="已经完成")]
    first = await runtime.tokenize_context(messages)
    restored = load_messages(dump_messages(messages))
    calls_after_first = len(client.calls)
    second = await runtime.tokenize_context(restored)
    assert second.breakdown == first.breakdown
    assert len(client.calls) == calls_after_first
    restored[0] = restored[0].model_copy(update={"content": [
        {"type": "text", "text": "你好"},
        {"type": "image", "base64": "A" * 1_000_000, "mime_type": "image/png"},
    ]})
    with_image = await runtime.tokenize_context(restored)
    assert with_image.breakdown["user"] == first.breakdown["user"] + 1024
    assert with_image.total < first.total + 3000
    appended = [*restored, ToolMessage(content="图中是流程图", tool_call_id="review")]
    with_tool = await runtime.tokenize_context(appended)
    assert with_tool.breakdown["tool_results"] > 0
    # 进入新轮清理思考字段后估算结果下降。
    restored[1].additional_kwargs["reasoning_content"] = "内部推理" * 20
    with_reasoning = await runtime.tokenize_context(restored)
    projected = project_reasoning(restored, "")
    assert (await runtime.tokenize_context(projected)).total < with_reasoning.total


async def test_completed_snapshot_includes_reply_text(tmp_path: Path) -> None:
    """请求前估值与包含最终回答的快照估值分别对应各自消息。"""
    runtime = make_runtime()
    set_default_model_runtime(runtime)
    question = HumanMessage(content="问题")
    answer = AIMessage(content="完整回答")
    before = (await runtime.tokenize_context([question])).breakdown
    before["system"] += 10
    before["tools"] += 20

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

    from app.core.config import settings

    outputs = [item async for item in stream_graph(
        SnapshotGraph(), [question], principal=ChatPrincipal("u", "c", tmp_path, tmp_path / "memory"), cfg=settings,
        runtime=runtime,
    )]
    outcome = next(item for item in outputs if isinstance(item, RunOutcome))
    expected = (await runtime.tokenize_context([question, answer])).breakdown
    assert outcome.snapshot is not None
    assert outcome.snapshot.breakdown == expected
    assert outcome.snapshot.tokens == sum(expected.values())
    assert next(item.data for item in outputs if isinstance(item, StreamEvent) and item.name == "context")["context_tokens"] == sum(before.values())


async def test_image_token_extension_receives_only_image_blocks() -> None:
    """图片由 ModelGate 按固定 1024 估算，纯文本模型能力不计视觉成本且不扫描 Base64 文本。"""
    block = {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "A" * 1000000}}
    text = HumanMessage(content="文字")
    message = HumanMessage(content=[{"type": "text", "text": "文字"}, block])
    multimodal = make_runtime(supports_vision=True)
    text_only = make_runtime(supports_vision=False)
    baseline = await multimodal.tokenize_context([text])
    assert (await multimodal.tokenize_context([message])).total == baseline.total + 1024
    assert (await text_only.tokenize_context([message])).total == baseline.total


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

    await context.ToolHistoryMiddleware(trigger=10000, runtime=make_runtime()).awrap_model_call(request, receive)
    assert calls == 1


async def test_checkpoint_and_final_snapshot_tokens_exact_and_zero_vs_multi_image_estimate(
    tmp_path: Path,
) -> None:
    """检查点与最终提交快照重新独立估算一致；纯文本模型下 0 图与多图文本基数一致。"""
    from dataclasses import replace
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from langchain_core.messages import AIMessageChunk
    from langchain_core.outputs import ChatGenerationChunk
    from langchain_core.tools import tool
    from app.agent.runtime.contracts import AgentRunContext
    from app.agent.roles.tutor import build_tutor_agent
    from app.core.config import settings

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

    context_snapshots: dict[int, tuple[int, dict[str, int]]] = {}
    for count in (0, 1, 3):
        runtime = make_runtime(supports_vision=True)
        set_default_model_runtime(runtime)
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
        async for item in stream_graph(graph, [make_msg(count)], principal=principal, cfg=cfg, runtime=runtime):
            if isinstance(item, RunCheckpoint):
                checkpoints.append(item)
            elif isinstance(item, RunOutcome):
                outcome = item
        assert checkpoints and outcome is not None and outcome.status == "completed" and outcome.snapshot is not None
        cp = checkpoints[-1]
        fresh = make_runtime(supports_vision=True)
        cp_recount = await fresh.tokenize_context(cp.snapshot.messages)
        assert cp.snapshot.breakdown == cp_recount.breakdown
        assert cp.snapshot.tokens == cp_recount.total
        final_recount = await fresh.tokenize_context(outcome.snapshot.messages)
        assert outcome.snapshot.breakdown == final_recount.breakdown
        assert outcome.snapshot.tokens == final_recount.total
        text_only = make_runtime(supports_vision=False)
        first_req = (await text_only.tokenize_context([make_msg(count)])).breakdown
        context_snapshots[count] = (sum(first_req.values()), first_req)

    assert context_snapshots[0] == context_snapshots[1] == context_snapshots[3]
