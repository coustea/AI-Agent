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

from app.agent.harness.context.images import encode_model_messages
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


async def test_model_encodes_current_image_only_in_request_copy(tmp_path: Path) -> None:
    """当前图片进入供应商请求，历史图片只发送路径，快照不含编码数据。"""
    images = tmp_path / "attachments"
    images.mkdir()
    (images / "2.png").write_bytes(b"current-image")
    messages = [*snapshot_messages([image_message(1), AIMessage(content="第一张图的分析")]),
                image_message(2)]
    request = await encode_model_messages(messages, workspace_backend(tmp_path))
    assert not any(block.get("type") == "image" for block in request[0].content)
    assert "attachments/1.png" in request[0].text
    assert "attachment_id=2" in request[2].content[1]["text"]
    assert base64.b64decode(request[2].content[2]["base64"]) == b"current-image"
    assert "extras" not in json.dumps([message.content for message in request])
    saved = dump_messages(messages)
    assert "base64" not in json.dumps(saved)
    assert load_messages(saved)[2].content[1]["url"] == "/attachments/2.png"


async def test_text_model_does_not_read_image_file(tmp_path: Path) -> None:
    """文本模式只提供复看入口，不读取不存在的图片原件。"""
    from langchain.agents.middleware.types import ModelRequest, ModelResponse
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from app.agent.harness.middleware.model_input import ContextInputMiddleware

    messages = [image_message(1)]
    model = GenericFakeChatModel(messages=iter([]))
    filtered = ContextInputMiddleware(allow_images=False, source_id="test")
    request = []

    async def capture(prepared: ModelRequest) -> ModelResponse:
        """捕获能力过滤后的实际文本请求。"""
        request.extend(await encode_model_messages(prepared.messages, workspace_backend(tmp_path)))
        return ModelResponse(result=[])

    await filtered.awrap_model_call(ModelRequest(model=model, messages=messages, state={}), capture)
    assert "review" not in request[0].text
    assert "attachments/1.png" in request[0].text
    assert all(block["type"] == "text" for block in request[0].content)


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_read_file_image_snapshot_preserves_path_without_base64(
    tmp_path: Path, asynchronous: bool,
) -> None:
    """真实文件工具在返回边界保存原件路径，快照和归档不产生重复编码。"""
    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    skills = tmp_path / "skills"
    skills.mkdir()
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2, role="tutor")
    image = principal.workspace_dir / "output" / "frame.png"
    image.write_bytes(b"tool-image")
    middleware = WorkspaceFilesystemMiddleware(backend=backend, role="tutor",
                                               max_execute_timeout=2,
                                               tool_token_limit_before_evict=4096)
    read_tool = next(tool for tool in middleware.tools if tool.name == "read_file")
    request = ToolCallRequest(
        tool_call={"id": "read", "name": "read_file", "args": {"file_path": "/output/frame.png"}},
        tool=read_tool, state={}, runtime=SimpleNamespace(tool_call_id="read"),
    )

    async def async_read(call: ToolCallRequest) -> ToolMessage | Command:
        """调用真实异步文件工具。"""
        return await read_tool.coroutine(**call.tool_call["args"], runtime=call.runtime)

    def sync_read(call: ToolCallRequest) -> ToolMessage | Command:
        """调用真实同步文件工具。"""
        return read_tool.func(**call.tool_call["args"], runtime=call.runtime)

    result = (await middleware.awrap_tool_call(request, async_read) if asynchronous
              else middleware.wrap_tool_call(request, sync_read))
    assert isinstance(result, ToolMessage)
    assert result.content[0]["url"] == "/output/frame.png"
    assert not (principal.workspace_dir / "blobs").exists()
    messages = [
        HumanMessage(content="检查画面"),
        AIMessage(content="", tool_calls=[request.tool_call]), result,
    ]
    stored = dump_messages(messages)
    assert "base64" not in json.dumps(stored)
    assert "deepagents_blob" not in json.dumps(stored)
    restored = load_messages(stored)
    request_messages = await encode_model_messages(restored, backend)
    assert base64.b64decode(request_messages[-1].content[0]["base64"]) == b"tool-image"
    historic = snapshot_messages(restored)
    assert historic[-1].content[0]["type"] == "text"
    assert "/output/frame.png" in historic[-1].text


def test_token_estimation_ignores_internal_attachment_metadata() -> None:
    """附件元数据不计入供应商文本估算，图片直接跳过。"""
    message = image_message(1)
    details: dict[str, int] = {}
    first = estimate_context([message], details=details)
    message.content[1]["extras"]["filename"] = "很长的内部展示名称" * 1000
    assert estimate_context([message]) == first
    assert "multimodal" not in details
    assert first == estimate_context([HumanMessage(content=message.content[0]["text"])])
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
    assert tokens.estimate_context(restored) == expected
    assert calls == []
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


def test_image_token_extension_receives_only_image_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    """图片估算入口可替换，默认忽略图片且不处理编码数据。"""
    from app.agent.harness.context import tokens
    block = {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "A" * 1000000}}
    assert tokens.estimate_image_tokens(block) == 0
    baseline = tokens.count_context_tokens([HumanMessage(content="文字")])
    seen = []
    def image_cost(image: dict[str, Any]) -> int:
        """模拟未来仅基于图片元数据计算成本。"""
        seen.append(image)
        return 7
    monkeypatch.setattr(tokens, "estimate_image_tokens", image_cost)
    assert tokens.count_context_tokens([HumanMessage(content=[{"type": "text", "text": "文字"}, block])]) == baseline + 7
    assert seen == [block]


async def test_response_cleanup_does_not_visit_request_history(monkeypatch: pytest.MonkeyPatch) -> None:
    """回复只处理新增消息，长历史不能触发第二次推理投影。"""
    from langchain.agents.middleware.types import ModelRequest, ModelResponse
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from app.agent.harness.middleware.model_input import ModelResponseMiddleware
    import app.agent.harness.middleware.model_input as inputs

    def reject_history(*args: Any, **kwargs: Any) -> list[Any]:
        """禁止回复处理重新投影整个请求历史。"""
        raise AssertionError("回复处理访问了历史投影")

    monkeypatch.setattr(inputs, "project_reasoning", reject_history)
    reply = AIMessage(content="答案", additional_kwargs={"reasoning_content": "内部推理"})

    async def answer(request: ModelRequest) -> ModelResponse:
        """返回已完成的模型回复。"""
        return ModelResponse(result=[reply])

    request = ModelRequest(model=GenericFakeChatModel(messages=iter([])),
                           messages=[HumanMessage(content="历史" * 10000)], tools=[], state={})
    response = await ModelResponseMiddleware(source_id="source").awrap_model_call(request, answer)
    assert response.result[0].content == "答案"
    assert "reasoning_content" not in response.result[0].additional_kwargs
    assert reply.additional_kwargs["reasoning_content"] == "内部推理"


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


async def test_first_turn_interleaved_images_survive_long_tool_chain_summary(
    tmp_path: Path,
) -> None:
    """验收 3：第一轮图文交错提问产生长工具链并触发摘要，摘要后请求完整保留原提问图文顺序与工具配对。"""
    from dataclasses import replace
    from langchain_core.exceptions import ContextOverflowError
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from langchain_core.messages import AIMessageChunk
    from langchain_core.outputs import ChatGenerationChunk
    from langchain_core.tools import tool
    from app.agent.runtime.contracts import AgentRunContext, RunOutcome
    from app.agent.roles.tutor import build_tutor_agent
    from app.agent.runtime.stream import stream_graph
    from app.agent.harness.context.messages import validate_messages

    skills = tmp_path / "skills"
    skills.mkdir()
    principal = ChatPrincipal("u", "c", tmp_path / "ws", tmp_path / "mem")
    principal.workspace_dir.mkdir(parents=True)
    principal.memory_dir.mkdir(parents=True)
    (principal.memory_dir / "AGENTS.md").write_text("学习者", encoding="utf-8")
    att_dir = principal.workspace_dir / "attachments"
    att_dir.mkdir()
    (att_dir / "imgA.png").write_bytes(b"PNG-A-PAYLOAD")
    (att_dir / "imgB.png").write_bytes(b"PNG-B-PAYLOAD")

    @tool
    async def inspect_step(step: str) -> str:
        """返回长工具结果以在第一轮即触发摘要。"""
        return f"STEP-{step}:" + ("详细日志数据" * 1200)

    captured_requests: list[list[Any]] = []
    summary_calls = 0

    class CaptureModel(GenericFakeChatModel):
        """记录发往模型的完整消息列表并区分摘要调用与主对话调用。"""

        script: list[AIMessage] = []

        def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
            """保持脚本模型不变。"""
            return self

        async def _agenerate(self, messages: list[Any], stop: Any = None, **kwargs: Any) -> Any:
            """同步/异步非流式调用供摘要模型使用。"""
            nonlocal summary_calls
            summary_calls += 1
            return await super()._agenerate(messages, stop=stop, **kwargs)

        async def _astream(self, messages: list[Any], stop: Any = None, **kwargs: Any) -> Any:
            """捕获主模型实际请求，并区分摘要模型调用与主对话调用。"""
            nonlocal summary_calls
            is_summary = not any(m.type == "system" for m in messages)
            if is_summary:
                summary_calls += 1
                yield ChatGenerationChunk(
                    message=AIMessageChunk(content="摘要：已完成前两步日志检索。"),
                    generation_info={"finish_reason": "stop"},
                )
                return
            captured_requests.append(list(messages))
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

    model = CaptureModel(
        messages=iter([AIMessage(content="摘要：已完成前两步日志检索。")]),
        script=[
            AIMessage(content="", tool_calls=[{"id": "c1", "name": "inspect_step", "args": {"step": "1"}}]),
            AIMessage(content="", tool_calls=[{"id": "c2", "name": "inspect_step", "args": {"step": "2"}}]),
            AIMessage(content="", tool_calls=[{"id": "c3", "name": "inspect_step", "args": {"step": "3"}}]),
            AIMessage(content="综合两张图与三步检查得出最终答案。"),
        ],
    )

    cfg = replace(
        settings,
        skills_dir=skills,
        agent=replace(
            settings.agent,
            llm=replace(settings.agent.llm, max_output_tokens=512, image_inputs=True),
            context=replace(
                settings.agent.context,
                context_window=24000,
                safety_ratio=0.05,
                tool_clear_ratio=0.99,
                tool_results_keep=10,
                summary_trigger_ratio=0.72,
                summary_target_ratio=0.20,
                tool_result_tokens=50000,
            ),
            tutor_mcp_tools=("inspect_step",),
        ),
    )
    run_ctx = AgentRunContext(principal=principal, cfg=cfg, mcp_tools=(inspect_step,))
    graph = build_tutor_agent(model, run_ctx)

    first_turn_question = HumanMessage(
        id="turn1-human",
        content=[
            {"type": "text", "text": "先看图 A 的公式"},
            {
                "type": "image", "url": "/attachments/imgA.png", "mime_type": "image/png",
                "extras": {
                    "attachment_id": "att-a", "filename": "shot.png", "kind": "image",
                    "stored": "attachments/imgA.png", "mime": "image/png",
                    "block_index": 2, "image_index": 1,
                },
            },
            {"type": "text", "text": "再对比图 B 的批注"},
            {
                "type": "image", "url": "/attachments/imgB.png", "mime_type": "image/png",
                "extras": {
                    "attachment_id": "att-b", "filename": "shot.png", "kind": "image",
                    "stored": "attachments/imgB.png", "mime": "image/png",
                    "block_index": 4, "image_index": 2,
                },
            },
        ],
    )

    outcome: RunOutcome | None = None
    async for item in stream_graph(graph, [first_turn_question], principal=principal, cfg=cfg):
        if isinstance(item, RunOutcome):
            outcome = item

    assert outcome is not None and outcome.status == "completed"
    assert summary_calls >= 1, "第一轮长工具链必须真实触发摘要"
    # 找到摘要后的实际模型请求（含 lc_source=summarization 消息）
    summarized_reqs = [
        req for req in captured_requests
        if any(
            isinstance(m, HumanMessage) and m.additional_kwargs.get("lc_source") == "summarization"
            for m in req
        )
    ]
    assert summarized_reqs, "未捕获到摘要后的模型请求"
    post_summary_req = summarized_reqs[-1]
    non_system = [m for m in post_summary_req if m.type != "system"]
    validate_messages(non_system)
    # 摘要后紧跟完整保留的第一轮图文交错消息，且保留原始文字、身份标注和原图 base64 顺序
    assert non_system[0].additional_kwargs.get("lc_source") == "summarization"
    preserved_user = non_system[1]
    assert isinstance(preserved_user, HumanMessage) and isinstance(preserved_user.content, list)
    blocks = preserved_user.content
    text_positions = [i for i, b in enumerate(blocks) if b.get("type") == "text"]
    img_blocks = [(i, base64.b64decode(b["base64"])) for i, b in enumerate(blocks) if b.get("type") == "image"]
    assert [payload for _, payload in img_blocks] == [b"PNG-A-PAYLOAD", b"PNG-B-PAYLOAD"]
    pos_text_a = next(i for i in text_positions if "先看图 A 的公式" in blocks[i]["text"])
    pos_cap_a = next(i for i in text_positions if "attachment_id=att-a" in blocks[i]["text"])
    pos_text_b = next(i for i in text_positions if "再对比图 B 的批注" in blocks[i]["text"])
    pos_cap_b = next(i for i in text_positions if "attachment_id=att-b" in blocks[i]["text"])
    assert pos_text_a < pos_cap_a < img_blocks[0][0] < pos_text_b < pos_cap_b < img_blocks[1][0]

    # 验证本轮输入本身超预算时先缩减文档片段，仍超限时明确抛出 ContextOverflowError
    doc_msg = HumanMessage(
        id="big-doc-turn",
        content=[
            {"type": "text", "text": "解释核心结论"},
            {
                "type": "text",
                "text": "附件：paper.pdf\n" + ("超长文档正文内容" * 800),
                "extras": {
                    "attachment_id": "doc-1", "filename": "paper.pdf", "kind": "pdf",
                    "stored": "attachments/doc-1.pdf", "extracted_path": "attachments/doc-1.extracted.md",
                    "content_state": "full",
                },
            },
        ],
    )
    doc_summary = BudgetedSummary(
        model=GenericFakeChatModel(messages=iter([])),
        backend=workspace_backend(tmp_path),
        budget=400,
        trigger=("tokens", 300),
        keep=("tokens", 100),
    )
    from langchain.agents.middleware.types import ModelRequest, ModelResponse
    seen_doc_req: list[ModelRequest] = []

    async def ok_handler(req: ModelRequest) -> ModelResponse:
        """捕获文档缩减后发往模型的请求。"""
        seen_doc_req.append(req)
        return ModelResponse(result=[AIMessage(content="ok")])

    await doc_summary.awrap_model_call(
        ModelRequest(model=GenericFakeChatModel(messages=iter([])), messages=[doc_msg], state={"messages": [doc_msg]}),
        ok_handler,
    )
    assert len(seen_doc_req) == 1
    assert "提取全文：/attachments/doc-1.extracted.md" in seen_doc_req[0].messages[0].content[1]["text"]

    # 不可缩减的纯用户长文本超预算时明确报 ContextOverflowError
    huge_raw = HumanMessage(id="huge-raw", content="不可缩减正文" * 600)
    with pytest.raises(ContextOverflowError):
        await doc_summary.awrap_model_call(
            ModelRequest(model=GenericFakeChatModel(messages=iter([])), messages=[huge_raw], state={"messages": [huge_raw]}),
            ok_handler,
        )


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
        first_req = estimate_context([make_msg(count)])
        request_estimates[count] = (sum(first_req.values()), first_req)

    assert request_estimates[0] == request_estimates[1] == request_estimates[3]


async def test_request_estimate_includes_actual_image_captions_and_snapshot_built_once(
    test_engine: Any, temp_roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回归 7 & 9：请求估值严格匹配含图片身份说明的最终发送文本，且同一快照仅构造计数一次。"""
    import hashlib
    from dataclasses import replace
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from langchain_core.messages import AIMessageChunk
    from langchain_core.outputs import ChatGenerationChunk
    from langchain_core.tools import tool
    from sqlmodel.ext.asyncio.session import AsyncSession
    from app.agent.harness.context import messages as ctx_messages
    from app.agent.harness.context.images import _image_identity_caption
    from app.agent.harness.context.tokens import TEXT_TOKEN_CACHE, estimate_text_tokens
    from app.agent.runtime.contracts import AgentRunContext, RunOutcome, StreamEvent
    from app.agent.roles.tutor import TutorAgent, build_tutor_agent
    from app.agent.runtime.stream import stream_graph
    from app.models import AgentRun, Conversation
    from app.services import runs as runs_module
    from tests.conftest import make_test_client, run_to_end
    from tests.test_chat_api_sse import login

    # --- 回归 7：捕获真实发往本地模型的最终请求，清除缓存后独立重算并与系统上报值严格对齐 ---
    skills = temp_roots[0] / "skills_est"
    skills.mkdir(parents=True, exist_ok=True)
    principal = ChatPrincipal("u", "c", temp_roots[0] / "ws_est", temp_roots[1] / "mem_est")
    principal.workspace_dir.mkdir(parents=True, exist_ok=True)
    principal.memory_dir.mkdir(parents=True, exist_ok=True)
    (principal.memory_dir / "AGENTS.md").write_text("学习者画像", encoding="utf-8")
    att_dir = principal.workspace_dir / "attachments"
    att_dir.mkdir(parents=True, exist_ok=True)
    small_png = b"\x89PNG\r\n\x1a\n" + b"S" * 64
    large_png = b"\x89PNG\r\n\x1a\n" + b"L" * 160_000
    (att_dir / "small.png").write_bytes(small_png)
    (att_dir / "large.png").write_bytes(large_png)

    captured_requests: list[tuple[list[Any], list[Any]]] = []

    class InspectModel(GenericFakeChatModel):
        """捕获绑定工具与发往模型的最终消息副本，返回带真实 usage 的回复。"""

        bound_tools: list[Any] = []

        def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
            return self.model_copy(update={"bound_tools": list(tools)})

        async def _astream(self, messages: list[Any], stop: Any = None, **kwargs: Any) -> Any:
            captured_requests.append((list(messages), list(self.bound_tools)))
            yield ChatGenerationChunk(
                message=AIMessageChunk(
                    content="已分析",
                    usage_metadata={"input_tokens": 123, "output_tokens": 12, "total_tokens": 135},
                ),
                generation_info={"finish_reason": "stop"},
            )

    cfg = replace(
        settings,
        skills_dir=skills,
        agent=replace(settings.agent, llm=replace(settings.agent.llm, image_inputs=True)),
    )

    def clear_caches(msgs: list[Any]) -> list[Any]:
        """深拷贝消息并彻底清除全部 _text_token_estimate 缓存。"""
        cleaned = []
        for m in msgs:
            meta = {k: v for k, v in m.response_metadata.items() if k != TEXT_TOKEN_CACHE}
            cleaned.append(m.model_copy(update={"response_metadata": meta}))
        return cleaned

    async def run_single(user_msg: HumanMessage) -> tuple[dict[str, Any], RunOutcome, list[Any], list[Any]]:
        captured_requests.clear()
        graph = build_tutor_agent(InspectModel(messages=iter([])), AgentRunContext(principal=principal, cfg=cfg))
        ctx_event: dict[str, Any] | None = None
        outcome: RunOutcome | None = None
        async for item in stream_graph(graph, [user_msg], principal=principal, cfg=cfg):
            if isinstance(item, StreamEvent) and item.name == "context":
                ctx_event = item.data
            elif isinstance(item, RunOutcome):
                outcome = item
        assert ctx_event is not None and outcome is not None and captured_requests
        req_msgs, req_tools = captured_requests[-1]
        return ctx_event, outcome, req_msgs, req_tools

    # 1) 纯文本基线
    msg_plain = HumanMessage(id="m-plain", content=[{"type": "text", "text": "请检查这张截图里的公式"}])
    ctx_plain, out_plain, req_plain, tools_plain = await run_single(msg_plain)
    recount_plain = estimate_context(clear_caches(req_plain), tools=tools_plain)
    assert ctx_plain["context_breakdown"] == recount_plain
    assert ctx_plain["context_tokens"] == sum(recount_plain.values())
    assert out_plain.input_tokens == 123 and out_plain.output_tokens == 12

    # 2) 仅增加图片二进制（外部无身份说明块，文字完全相同）-> 估值与纯文本完全一致
    msg_ext_img = HumanMessage(id="m-ext", content=[
        {"type": "text", "text": "请检查这张截图里的公式"},
        {"type": "image", "url": "https://example.test/p.png", "mime_type": "image/png", "extras": {
            "filename": "p.png", "kind": "image", "stored": "https://example.test/p.png", "mime": "image/png",
        }},
    ])
    ctx_ext, _, req_ext, tools_ext = await run_single(msg_ext_img)
    recount_ext = estimate_context(clear_caches(req_ext), tools=tools_ext)
    assert ctx_ext["context_breakdown"] == recount_ext
    assert ctx_ext["context_tokens"] == ctx_plain["context_tokens"]

    # 3) 带已校验附件图片（附带实际发送的身份说明块）：分别使用小图与 160KB 大图，且精确核对增量
    ref_small = {
        "attachment_id": "att-img-1", "filename": "shot.png", "kind": "image",
        "stored": "attachments/small.png", "mime": "image/png", "block_index": 2, "image_index": 1,
    }
    ref_large = {**ref_small, "stored": "attachments/large.png"}
    msg_small = HumanMessage(id="m-small", content=[
        {"type": "text", "text": "请检查这张截图里的公式"},
        {"type": "image", "url": "/attachments/small.png", "mime_type": "image/png", "extras": ref_small},
    ])
    msg_large = HumanMessage(id="m-large", content=[
        {"type": "text", "text": "请检查这张截图里的公式"},
        {"type": "image", "url": "/attachments/large.png", "mime_type": "image/png", "extras": ref_large},
    ])
    ctx_small, _, req_small, tools_small = await run_single(msg_small)
    ctx_large, _, req_large, tools_large = await run_single(msg_large)

    recount_small = estimate_context(clear_caches(req_small), tools=tools_small)
    recount_large = estimate_context(clear_caches(req_large), tools=tools_large)
    assert ctx_small["context_breakdown"] == recount_small
    assert ctx_small["context_tokens"] == sum(recount_small.values())
    assert ctx_large["context_breakdown"] == recount_large
    assert ctx_large["context_tokens"] == sum(recount_large.values())

    # 精确校验：增加一段实际发送的身份说明文本，估值恰好增加该段文本的 token 估值！
    expected_caption_small = _image_identity_caption(ref_small, "att-img-1")
    expected_caption_large = _image_identity_caption(ref_large, "att-img-1")
    assert ctx_small["context_tokens"] - ctx_plain["context_tokens"] == estimate_text_tokens(expected_caption_small)
    assert ctx_small["context_breakdown"]["user"] - ctx_plain["context_breakdown"]["user"] == estimate_text_tokens(expected_caption_small)
    # 大小图片路径字符等长（small.png vs large.png），但二进制体积相差 2000 倍 -> 估值严格相同！
    assert len(expected_caption_small) == len(expected_caption_large)
    assert ctx_small["context_tokens"] == ctx_large["context_tokens"]

    # --- 回归 9：检查点节流前移、同一份快照只调用一次 build_snapshot，且与库内重载清缓存全算一致 ---
    build_calls: list[int] = []
    real_build_snapshot = ctx_messages.build_snapshot

    def spy_build_snapshot(msgs: Any) -> Any:
        build_calls.append(len(msgs))
        return real_build_snapshot(msgs)

    monkeypatch.setattr("app.agent.runtime.stream.build_snapshot", spy_build_snapshot)
    monkeypatch.setattr(runs_module, "CHECKPOINT_INTERVAL", 60.0)

    @tool
    async def fast_step(step: str) -> str:
        """快速工具步骤，连续触发多个工具批次以验证检查点节流。"""
        return f"step-done:{step}"

    turn_scripts: list[list[AIMessage]] = [
        # Send 轮：连续 3 步快速工具调用（第 1 步建检查点，第 2/3 步被节流不建快照）+ 最终回答（建最终快照）
        [
            AIMessage(content="", tool_calls=[{"id": "s1", "name": "fast_step", "args": {"step": "1"}}]),
            AIMessage(content="", tool_calls=[{"id": "s2", "name": "fast_step", "args": {"step": "2"}}]),
            AIMessage(content="", tool_calls=[{"id": "s3", "name": "fast_step", "args": {"step": "3"}}]),
            AIMessage(content="三步全部完成并写入最终快照"),
        ],
        # Regenerate 轮：禁用检查点（checkpoint_interval=None），整轮仅最终回答调用 1 次 build_snapshot
        [
            AIMessage(content="", tool_calls=[{"id": "r1", "name": "fast_step", "args": {"step": "regen"}}]),
            AIMessage(content="重生成后的最终回答"),
        ],
    ]
    current_script: list[AIMessage] = []

    class RapidToolModel(GenericFakeChatModel):
        """按轮次弹出多步工具调用与最终回答脚本。"""

        def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
            return self

        async def _astream(self, messages: list[Any], stop: Any = None, **kwargs: Any) -> Any:
            reply = current_script.pop(0)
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

    cfg_snap = replace(
        settings,
        skills_dir=skills,
        chat_workspace_dir=temp_roots[0],
        memory_dir=temp_roots[1],
        agent=replace(settings.agent, tutor_mcp_tools=("fast_step",)),
    )
    monkeypatch.setattr("app.agent.roles.tutor.build_chat_model", lambda _cfg: RapidToolModel(messages=iter([])))
    tutor_agent = TutorAgent(cfg=cfg_snap)
    tutor_agent.mcp_tools = [fast_step]

    async with make_test_client(agent=tutor_agent, workspace_root=temp_roots[0], memory_root=temp_roots[1]) as client:
        headers = await login(client)
        conv_id = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]

        # 1) 普通 send 轮
        current_script.extend(turn_scripts[0])
        build_calls.clear()
        resp1 = await run_to_end(client, f"/api/v1/conversations/{conv_id}/runs", headers=headers, json={
            "action": "send",
            "content": [{"type": "text", "text": "连续执行三步工具"}],
        })
        assert resp1.status_code == 200
        # 严格 2 次：1 次首工具检查点（工具 2/3 被节流跳过），1 次含最终回答的终态快照；Service 保存时零额外调用。
        assert len(build_calls) == 2

        async with AsyncSession(test_engine, expire_on_commit=False) as session:
            conv_row = await session.get(Conversation, conv_id)
            assert conv_row is not None
            reloaded = load_messages(json.loads(json.dumps(conv_row.context_messages)))
            # 最终回答必须包含在最终快照里
            assert isinstance(reloaded[-1], AIMessage) and "三步全部完成" in str(reloaded[-1].content)
            # 清空所有消息估值缓存后独立全算，必须与数据库持久化结果完全一致
            recounted = estimate_context(clear_caches(reloaded))
            assert conv_row.context_breakdown == recounted
            assert conv_row.context_tokens == sum(recounted.values())

            # 发送前请求估值（含 system+tools）与回答后历史快照估值分别保存
            from sqlmodel import select
            run_row = (await session.exec(select(AgentRun).where(AgentRun.conversation_id == conv_id))).first()
            assert run_row is not None and run_row.usage is not None
            req_est = run_row.usage["request_estimate"]
            assert req_est["tokens"] > conv_row.context_tokens
            assert req_est["breakdown"]["system"] > 0 and req_est["breakdown"]["tools"] > 0
            assert conv_row.context_breakdown["system"] == 0 and conv_row.context_breakdown["tools"] == 0

        # 2) 重生成轮：checkpoint_interval=None，完全不构造检查点快照，仅最终提交构造 1 次
        current_script.extend(turn_scripts[1])
        build_calls.clear()
        resp2 = await run_to_end(client, f"/api/v1/conversations/{conv_id}/runs", headers=headers, json={
            "action": "regenerate",
        })
        assert resp2.status_code == 200
        assert len(build_calls) == 1
        async with AsyncSession(test_engine, expire_on_commit=False) as session:
            conv_row2 = await session.get(Conversation, conv_id)
            assert conv_row2 is not None
            reloaded2 = load_messages(json.loads(json.dumps(conv_row2.context_messages)))
            assert isinstance(reloaded2[-1], AIMessage) and "重生成后的最终回答" in str(reloaded2[-1].content)
            recounted2 = estimate_context(clear_caches(reloaded2))
            assert conv_row2.context_breakdown == recounted2
            assert conv_row2.context_tokens == sum(recounted2.values())
