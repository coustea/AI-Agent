"""Agent 执行回归：框架上下文中间件、作用域解耦、有界 Shell 与模型能力过滤。"""

from __future__ import annotations

import base64
import hashlib
from pathlib import Path
from typing import Any

import pytest
from deepagents.middleware.filesystem import FilesystemMiddleware
from deepagents.middleware.patch_tool_calls import PatchToolCallsMiddleware
from deepagents.middleware.unsupported_content import UnsupportedContentMiddleware
from langchain.agents import create_agent
from langchain.agents.middleware.types import (
    ExtendedModelResponse,
    ModelRequest,
    ModelResponse,
    ToolCallRequest,
)
from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, RemoveMessage, ToolMessage
from langchain_core.messages.content import create_image_block, create_text_block
from langchain_core.outputs import ChatResult
from langgraph.errors import GraphBubbleUp
from pydantic import Field

from app.agent.execution.middleware.context import MainContextMiddleware
from app.agent.execution.middleware.tool_scope import ToolScopeMiddleware
from app.agent.execution.middleware.observability import ObservabilityMiddleware
from app.agent.prompts.loader import load_prompt
from app.agent.sandbox import AsyncLocalShellBackend
from app.agent.execution.contracts import (
    AgentRunContext,
    ChatPrincipal,
    LiveEvent,
    PersistMessage,
    RunResult,
    current_role,
)
from app.agent.llm import (
    ModelRuntime,
    ReasoningChatOpenAI,
    build_model,
    close_model_client,
)
from app.agent.execution.stream import stream_graph
from app.core.config import ContextSettings, settings
from tests.conftest import workspace_backend
from tests.token_support import make_capabilities, make_runtime


class _BoundFakeModel(GenericFakeChatModel):
    """支持语义工具绑定并记录模型输入消息的轻量测试模型。"""

    captured: list[list[Any]] = Field(default_factory=list)

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        return self

    def _generate(
        self,
        messages: list[Any],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        """记录本轮模型实际收到的上下文，供上下文与持久化边界断言。"""
        self.captured.append(list(messages))
        return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)


@pytest.mark.asyncio
async def test_framework_filesystem_offloads_and_rehydrates_inline_image(
    tmp_path: Path,
) -> None:
    """deepagents 文件系统中间件把内联图片卸载为内容寻址 Blob，并将原图交给模型。"""
    backend = workspace_backend(tmp_path)
    middleware = FilesystemMiddleware(
        backend=backend,
        tools=["ls", "read_file", "write_file", "edit_file", "delete", "glob", "grep", "execute"],
        max_execute_timeout=10,
        offload_binary_content=True,
    )
    payload = _tiny_png_b64()
    raw = base64.b64decode(payload)
    digest = hashlib.sha256(raw).hexdigest()
    human = HumanMessage(
        id="user-image",
        content_blocks=[
            create_text_block(text="附件1：a.png。"),
            create_image_block(base64=payload, mime_type="image/png"),
        ],
    )
    seen: list[list[Any]] = []

    async def handler(request: ModelRequest) -> ModelResponse:
        seen.append(list(request.messages))
        return ModelResponse(result=[AIMessage(content="ok")])

    request = ModelRequest(
        model=_BoundFakeModel(messages=iter([])),
        messages=[human],
        tools=[],
        state={"messages": [human]},
    )
    response = await middleware.awrap_model_call(request, handler)
    assert isinstance(response, ExtendedModelResponse)
    assert seen[0][0].content_blocks[-1]["base64"] == payload
    assert (tmp_path / "blobs" / digest).read_bytes() == raw
    assert response.command is not None
    state_message = response.command.update["messages"][0]
    assert state_message.id == "user-image"
    assert state_message.content_blocks[-1]["deepagents_blob"] == digest
    assert "base64" not in state_message.content_blocks[-1]


@pytest.mark.asyncio
async def test_framework_unsupported_content_filters_image_blocks_for_text_models() -> None:
    """文本模型由框架按 profile 移除图片块并保留应用层附件说明文字。"""
    model = ReasoningChatOpenAI(
        model="text-only",
        api_key="k",
        base_url="http://127.0.0.1:9999/v1",
        reasoning_mode="off",
        profile={"image_inputs": False, "image_tool_message": False},
    )
    middleware = UnsupportedContentMiddleware()
    human = HumanMessage(
        content_blocks=[
            create_text_block(text="附件1：a.png；原件：/attachments/a.png。"),
            create_image_block(base64=_tiny_png_b64(), mime_type="image/png"),
        ],
    )
    seen: list[list[Any]] = []

    async def handler(request: ModelRequest) -> ModelResponse:
        seen.append(list(request.messages))
        return ModelResponse(result=[AIMessage(content="ok")])

    request = ModelRequest(model=model, messages=[human], tools=[], state={})
    response = await middleware.awrap_model_call(request, handler)
    assert isinstance(response, ModelResponse)
    blocks = seen[0][0].content_blocks
    assert blocks[0]["type"] == "text" and "/attachments/a.png" in blocks[0]["text"]
    assert all(block.get("type") != "image" for block in blocks)
    assert any(
        block.get("type") == "text" and "does not support image content" in block.get("text", "")
        for block in blocks
    )


@pytest.mark.asyncio
async def test_framework_patch_does_not_persist_synthetic_tool_message(tmp_path: Path) -> None:
    """真实 Graph 中框架补齐的中断工具回执只进入模型请求，不产生新的落库消息。"""
    model = _BoundFakeModel(messages=iter([AIMessage(content="修复完成")]))
    graph = create_agent(
        model=model,
        tools=[],
        middleware=[PatchToolCallsMiddleware()],
    )
    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    history = [
        HumanMessage(content="继续", id="user-1"),
        AIMessage(
            id="assistant-1",
            content="",
            tool_calls=[{"id": "call-1", "name": "read_file", "args": {}}],
        ),
    ]
    outputs = [
        output async for output in stream_graph(
            graph,
            history,
            principal=principal,
            cfg=settings,
        )
    ]
    repaired = [message for message in model.captured[-1] if isinstance(message, ToolMessage)]
    assert repaired and repaired[-1].tool_call_id == "call-1"
    assert repaired[-1].status == "error"
    persisted = [
        output.message for output in outputs if isinstance(output, PersistMessage)
    ]
    assert all(not isinstance(message, ToolMessage) for message in persisted)
    assert persisted and isinstance(persisted[-1], AIMessage)
    assert persisted[-1].content == "修复完成"
    assert any(isinstance(output, RunResult) and output.status == "completed" for output in outputs)


@pytest.mark.asyncio
async def test_framework_patch_tool_calls_repairs_dangling_call_in_memory() -> None:
    """deepagents PatchToolCallsMiddleware 为中断遗留调用补错误回执，不修改原始历史。"""
    middleware = PatchToolCallsMiddleware()
    original = [
        HumanMessage(content="读文件"),
        AIMessage(
            id="ai-call",
            content="",
            tool_calls=[{"id": "call-1", "name": "read_file", "args": {"file_path": "/a"}}],
        ),
    ]
    result = middleware.before_agent({"messages": list(original)}, None)
    assert result is not None
    patched = result["messages"]
    tool_message = next(message for message in patched if isinstance(message, ToolMessage))
    assert tool_message.tool_call_id == "call-1"
    assert tool_message.status == "error"
    assert "did not complete" in str(tool_message.text)
    assert len(original) == 2


@pytest.mark.asyncio
async def test_build_model_profile_follows_catalog_capabilities() -> None:
    """Mentorly 按网关目录的视觉能力生成 profile，并透传窗口上限。"""
    runtime = make_runtime(
        model="model-a",
        capabilities=make_capabilities(
            context_window=8192,
            max_output_tokens=1024,
        ),
    )
    model = build_model(runtime, streaming=False, reasoning="off")
    try:
        assert model.profile["image_inputs"] is True
        assert model.profile["image_tool_message"] is True
        assert model.profile["max_input_tokens"] == 8192
        assert model.profile["max_output_tokens"] == 1024
    finally:
        await close_model_client(model)

    text_runtime = make_runtime(
        model="text-only",
        capabilities=make_capabilities(vision=False, context_window=4096, max_output_tokens=512),
    )
    text_model = build_model(text_runtime, streaming=False, reasoning="off")
    try:
        assert text_model.profile["image_inputs"] is False
        assert text_model.profile["image_tool_message"] is False
    finally:
        await close_model_client(text_model)

    override_caps = make_capabilities(
        context_window=65536,
        max_output_tokens=4096,
    )
    catalog_runtime = ModelRuntime(
        model="model-a",
        api_key="test-only",
        catalog={
            "model-a": make_capabilities(),
            "model-b": override_caps,
        },
    )
    override_model = build_model(
        catalog_runtime, model="model-b", streaming=False, reasoning="off",
    )
    try:
        assert override_model.profile["image_inputs"] is True
        assert override_model.profile["image_tool_message"] is True
        assert override_model.profile["max_input_tokens"] == 65536
        assert override_model.profile["max_output_tokens"] == 4096
    finally:
        await close_model_client(override_model)


def _tiny_png_b64() -> str:
    """返回最小合法 PNG Base64（不依赖 Pillow）。"""
    return base64.b64encode(
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\xf8\xcf\xc0"
        b"\x00\x00\x03\x01\x01\x00\xc9\xfe\x92\xef\x00\x00\x00\x00IEND\xaeB`\x82"
    ).decode("ascii")


@pytest.mark.asyncio
async def test_main_context_middleware_clears_tools_and_skips_summary_after_recheck(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MainContextMiddleware 实测达清理线后清理旧工具并复测；复测低于摘要线时不触发摘要。"""
    runtime = make_runtime()
    cfg = ContextSettings(
        clear_tools_ratio=0.72, summarize_ratio=0.85, tool_results_keep=1, summarize_keep_messages=2,
    )
    middleware = MainContextMiddleware(runtime, cfg)
    estimates = iter([
        {"model": runtime.model, "input_tokens": 800, "input_budget": 1000, "context_window": 2048, "exceeds": False},
        {"model": runtime.model, "input_tokens": 500, "input_budget": 1000, "context_window": 2048, "exceeds": False},
    ])

    async def fake_estimate(_runtime: ModelRuntime, _payload: dict[str, Any]) -> dict[str, Any]:
        """按预设序列返回 ModelGate 估算结果。"""
        return next(estimates)

    monkeypatch.setattr("app.agent.execution.middleware.context.estimate_context", fake_estimate)
    history: list[Any] = [
        HumanMessage(content="旧问题"),
        AIMessage(content="", tool_calls=[{"id": "t1", "name": "read_file", "args": {"file_path": "/a"}}]),
        ToolMessage(content="旧工具结果", tool_call_id="t1", name="read_file"),
        AIMessage(content="", tool_calls=[{"id": "t2", "name": "read_file", "args": {"file_path": "/b"}}]),
        ToolMessage(content="新工具结果", tool_call_id="t2", name="read_file"),
        HumanMessage(content="当前问题"),
    ]
    seen: list[list[Any]] = []
    model = _BoundFakeModel(messages=iter([AIMessage(content="不应调用摘要")]))

    async def handler(req: ModelRequest) -> ModelResponse:
        seen.append(list(req.messages))
        return ModelResponse(result=[AIMessage(content="完成")])

    response = await middleware.awrap_model_call(
        ModelRequest(model=model, messages=history, tools=[], state={}), handler,
    )
    assert isinstance(response, ModelResponse)
    sent = seen[0]
    assert sent[2].content == "[早先工具结果已清理]"
    assert sent[4].content == "新工具结果"
    assert sent[1].tool_calls[0]["args"] == {}
    assert sent[3].tool_calls[0]["args"] == {"file_path": "/b"}
    assert history[2].content == "旧工具结果"
    assert history[1].tool_calls[0]["args"] == {"file_path": "/a"}


@pytest.mark.asyncio
async def test_main_context_middleware_summarizes_and_preserves_tool_pair(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """超过摘要阈值时生成摘要并保留工具调用配对，返回 ExtendedModelResponse 更新内存状态。"""
    runtime = make_runtime()
    cfg = ContextSettings(
        clear_tools_ratio=0.0, summarize_ratio=0.85, tool_results_keep=1, summarize_keep_messages=3,
    )
    middleware = MainContextMiddleware(runtime, cfg)
    estimates = iter([
        {"model": runtime.model, "input_tokens": 900, "input_budget": 1000, "context_window": 2048, "exceeds": False},
        {"model": runtime.model, "input_tokens": 300, "input_budget": 1000, "context_window": 2048, "exceeds": False},
    ])

    async def fake_estimate(_runtime: ModelRuntime, _payload: dict[str, Any]) -> dict[str, Any]:
        """按预设序列返回 ModelGate 估算结果。"""
        return next(estimates)

    monkeypatch.setattr("app.agent.execution.middleware.context.estimate_context", fake_estimate)
    model = _BoundFakeModel(messages=iter([AIMessage(content="旧历史摘要")]))
    history: list[Any] = [
        HumanMessage(id="m1", content="很久以前的问题"),
        AIMessage(id="m2", content="", tool_calls=[{"id": "t1", "name": "read_file", "args": {"file_path": "/a"}}]),
        ToolMessage(id="m3", content="旧工具结果", tool_call_id="t1", name="read_file"),
        HumanMessage(id="m4", content="当前问题"),
        AIMessage(id="m5", content="本轮已有回答"),
    ]
    seen: list[list[Any]] = []

    async def handler(req: ModelRequest) -> ModelResponse:
        seen.append(list(req.messages))
        return ModelResponse(result=[AIMessage(id="m6", content="最终回答")])

    result = await middleware.awrap_model_call(
        ModelRequest(model=model, messages=history, tools=[], state={}), handler,
    )
    assert isinstance(result, ExtendedModelResponse)
    assert result.command is not None
    updated = result.command.update["messages"]
    assert isinstance(updated[0], RemoveMessage)
    summary = updated[1]
    assert isinstance(summary, HumanMessage)
    assert "旧历史摘要" in summary.content
    assert summary.additional_kwargs.get("lc_source") == "summarization"
    assert any(isinstance(m, AIMessage) and m.tool_calls and m.tool_calls[0]["id"] == "t1" for m in updated)
    assert any(isinstance(m, ToolMessage) and m.tool_call_id == "t1" for m in updated)
    assert updated[-1].id == "m6"
    assert history[0].content == "很久以前的问题"


@pytest.mark.asyncio
async def test_main_context_middleware_skips_compaction_when_estimate_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ModelGate 估算不可用时直接透传请求，不退化为本地 Token 估算。"""
    runtime = make_runtime()
    middleware = MainContextMiddleware(runtime, ContextSettings())

    async def unavailable(_runtime: ModelRuntime, _payload: dict[str, Any]) -> None:
        """模拟网关估算接口不可用。"""
        return None

    monkeypatch.setattr("app.agent.execution.middleware.context.estimate_context", unavailable)
    model = _BoundFakeModel(messages=iter([AIMessage(content="不应生成")]))
    history = [HumanMessage(content="旧问题" * 100), AIMessage(content="旧回答" * 100)]

    async def handler(req: ModelRequest) -> ModelResponse:
        assert list(req.messages) == history
        return ModelResponse(result=[AIMessage(content="透传成功")])

    response = await middleware.awrap_model_call(
        ModelRequest(model=model, messages=history, tools=[], state={}), handler,
    )
    assert isinstance(response, ModelResponse)
    assert response.result[0].content == "透传成功"


@pytest.mark.asyncio
async def test_tool_scope_is_independent_from_observability(tmp_path: Path) -> None:
    """工具上下文由 ToolScopeMiddleware 提供，与只读观测中间件完全解耦。"""
    run_ctx = AgentRunContext(
        principal=ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory"),
        cfg=settings,
    )
    request = ToolCallRequest(
        tool_call={"id": "call-1", "name": "lookup", "args": {}},
        tool=None,
        state={},
        runtime=None,  # type: ignore[arg-type]
    )

    async def handler(_req: ToolCallRequest) -> ToolMessage:
        assert current_role() == "tutor"
        return ToolMessage(content="ok", tool_call_id="call-1", name="lookup")

    async def observe_handler(_req: ToolCallRequest) -> ToolMessage:
        assert current_role() is None
        return ToolMessage(content="ok", tool_call_id="call-1", name="lookup")

    result = await ToolScopeMiddleware("tutor", run_ctx).awrap_tool_call(request, handler)
    assert isinstance(result, ToolMessage) and result.status == "success"
    assert current_role() is None

    # Observability 只透传结果，不设置或清理上下文变量。
    observed = await ObservabilityMiddleware("tutor").awrap_tool_call(request, observe_handler)
    assert isinstance(observed, ToolMessage) and observed.status == "success"


@pytest.mark.asyncio
async def test_observability_projects_redacted_terminal_tool_progress(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """观测层直接发布脱敏有界的最终字段，显式来源才映射为 sources。"""
    events: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "app.agent.execution.middleware.observability.get_stream_writer",
        lambda: events.append,
    )
    search_request = ToolCallRequest(
        tool_call={"id": "call-search", "name": "search_knowledge", "args": {}},
        tool=None,
        state={},
        runtime=None,  # type: ignore[arg-type]
    )

    async def search_handler(_req: ToolCallRequest) -> ToolMessage:
        return ToolMessage(
            content="Authorization: Bearer secret-token",
            tool_call_id="call-search",
            name="search_knowledge",
            artifact={"sources": [{"title": "笔记", "url": "https://example.test/a?key=secret"}]},
        )

    result = await ObservabilityMiddleware("tutor").awrap_tool_call(search_request, search_handler)
    assert isinstance(result, ToolMessage)
    final = events[-1]
    assert final["state"] == "completed"
    assert final["result"] == ""
    assert final["sources"] == [
        {"title": "笔记", "url": "https://example.test/a?[redacted]"},
    ]
    assert "artifact" not in final and "raw_result" not in final

    events.clear()
    execute_request = ToolCallRequest(
        tool_call={"id": "call-exec", "name": "execute", "args": {}},
        tool=None,
        state={},
        runtime=None,  # type: ignore[arg-type]
    )

    async def execute_handler(_req: ToolCallRequest) -> ToolMessage:
        return ToolMessage(
            content=f"token=super-secret /.temp/a.py /output/report.pdf {'x' * 3000}",
            tool_call_id="call-exec",
            name="execute",
            status="error",
            artifact={"exit_code": 7},
        )

    await ObservabilityMiddleware("tutor").awrap_tool_call(execute_request, execute_handler)
    final = events[-1]
    assert final["state"] == "failed"
    assert final["exit_code"] == 7
    assert "super-secret" not in final["result"]
    assert "[redacted]" in final["result"]
    assert "/.temp/" not in final["result"] and "/output/" not in final["result"]
    assert "临时文件" in final["result"] and "report.pdf" in final["result"]
    assert len(final["result"]) <= 2000
    assert "artifact" not in final and "raw_result" not in final


@pytest.mark.asyncio
async def test_observability_does_not_mark_graph_bubble_up_as_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """图控制流中断不是任务取消，不应发布泄露到端的 cancelled 状态。"""
    events: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "app.agent.execution.middleware.observability.get_stream_writer",
        lambda: events.append,
    )

    class _Bubble(GraphBubbleUp):
        """模拟 LangGraph 内部控制流中断。"""

    request = ToolCallRequest(
        tool_call={"id": "call-bubble", "name": "lookup", "args": {}},
        tool=None,
        state={},
        runtime=None,  # type: ignore[arg-type]
    )

    async def bubble_handler(_req: ToolCallRequest) -> ToolMessage:
        raise _Bubble()

    with pytest.raises(_Bubble):
        await ObservabilityMiddleware("tutor").awrap_tool_call(request, bubble_handler)
    assert [event["state"] for event in events] == ["running"]


def test_private_state_scanner_covers_mcp_and_framework_keys() -> None:
    """复用 deepagents 扫描器可识别 MCP 与框架内置私有状态，避免转发给子智能体。"""
    from deepagents.middleware._state import private_state_field_names
    from deepagents.middleware.skills import SkillsMiddleware
    from langchain.agents.middleware import ModelCallLimitMiddleware

    from app.agent.mcp.middleware import MCPState

    keys = private_state_field_names(
        MCPState,
        ModelCallLimitMiddleware.state_schema,
        SkillsMiddleware.state_schema,
    )
    assert {"mcp_loaded", "run_model_call_count", "skills_load_errors"} <= keys


async def test_shell_backend_bounded_output_and_prompt_contracts(tmp_path: Path) -> None:
    """Shell 输出上限生效，子智能体占位符与工作区边界提示词可加载。"""
    shell = AsyncLocalShellBackend(root_dir=tmp_path, timeout=10, max_output_bytes=256)
    result = await shell.aexecute("python3 -c \"print('X' * 5000)\"")
    assert result.truncated is True and result.exit_code == 0
    assert len(result.output.encode("utf-8")) < 512
    subagent_prompt = load_prompt("middleware/subagent")
    assert "{available_agents}" in subagent_prompt.body


@pytest.mark.asyncio
async def test_stream_and_persistence_work_without_observability_middleware(tmp_path: Path) -> None:
    """完全不装配观测中间件时，流式正文、PersistMessage 与终态仍正常。"""
    model = _BoundFakeModel(messages=iter([AIMessage(content="无观测回答")]))
    graph = create_agent(model=model, tools=[], middleware=[])
    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    outputs = []
    async for output in stream_graph(
        graph,
        [HumanMessage(content="问题")],
        principal=principal,
        cfg=settings,
    ):
        outputs.append(output)
    assert any(isinstance(item, LiveEvent) and item.name == "message" for item in outputs)
    persisted = [item.message for item in outputs if isinstance(item, PersistMessage)]
    assert persisted and persisted[-1].content == "无观测回答"
    assert any(isinstance(item, RunResult) and item.status == "completed" for item in outputs)


def test_reasoning_model_marks_model_source_on_content_chunk() -> None:
    """流式首个内容分片即携带 model_source，不依赖 finish_reason 帧。"""
    client = ReasoningChatOpenAI(
        model="demo", api_key="k", base_url="http://127.0.0.1:9999/v1", model_source="src-1",
        reasoning_mode="off",
    )
    chunk = client._convert_chunk_to_generation_chunk(
        {"choices": [{"delta": {"content": "hello", "reasoning_content": "think"}, "finish_reason": None}]},
        AIMessageChunk,
        None,
    )
    assert chunk is not None
    assert chunk.message.response_metadata["model_source"] == "src-1"
    assert chunk.message.additional_kwargs["reasoning_content"] == "think"


@pytest.mark.asyncio
async def test_observability_emits_redacted_bounded_args_on_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """工具开始执行时立即发布脱敏且有界的 args（含 write_todos、edit_file、write_file）。"""
    events: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "app.agent.execution.middleware.observability.get_stream_writer",
        lambda: events.append,
    )

    async def ok_handler(_req: ToolCallRequest) -> ToolMessage:
        return ToolMessage(content="ok", tool_call_id="c1", name="t")

    todo_req = ToolCallRequest(
        tool_call={
            "id": "call-todo",
            "name": "write_todos",
            "args": {
                "todos": [
                    {"content": "第一步", "status": "completed"},
                    {"content": "第二步 token=secret123", "status": "in_progress"},
                ]
            },
        },
        tool=None,
        state={},
        runtime=None,  # type: ignore[arg-type]
    )
    await ObservabilityMiddleware("tutor").awrap_tool_call(todo_req, ok_handler)
    running = events[0]
    assert running["state"] == "running"
    assert running["args"]["todos"][0] == {"content": "第一步", "status": "completed"}
    assert "secret123" not in running["args"]["todos"][1]["content"]
    assert "[redacted]" in running["args"]["todos"][1]["content"]

    events.clear()
    edit_req = ToolCallRequest(
        tool_call={
            "id": "call-edit",
            "name": "edit_file",
            "args": {
                "file_path": "/.temp/a.py",
                "old_string": "x = 1",
                "new_string": "x = 2",
                "replace_all": False,
            },
        },
        tool=None,
        state={},
        runtime=None,  # type: ignore[arg-type]
    )
    await ObservabilityMiddleware("tutor").awrap_tool_call(edit_req, ok_handler)
    assert events[0]["args"] == {
        "file_path": "临时文件",
        "replace_all": False,
        "old_string": "x = 1",
        "new_string": "x = 2",
    }

    events.clear()
    big_content = "line\n" * 1500
    write_req = ToolCallRequest(
        tool_call={
            "id": "call-write",
            "name": "write_file",
            "args": {"file_path": "/output/demo.py", "content": big_content},
        },
        tool=None,
        state={},
        runtime=None,  # type: ignore[arg-type]
    )
    await ObservabilityMiddleware("tutor").awrap_tool_call(write_req, ok_handler)
    w_args = events[0]["args"]
    assert w_args["file_path"] == "demo.py"
    assert w_args["characters"] == len(big_content)
    assert w_args["content_truncated"] is True
    assert len(w_args["content"]) <= 4000


def test_message_text_columns_use_mysql_longtext() -> None:
    """MySQL 下 messages.content/thinking 必须用 LONGTEXT，避免长回答或思考超过 TEXT 64 KB 导致落库失败。"""
    from sqlalchemy.dialects import mysql

    from app.models import Message

    dialect = mysql.dialect()
    assert Message.__table__.c.content.type.compile(dialect=dialect) == "LONGTEXT"
    assert Message.__table__.c.thinking.type.compile(dialect=dialect) == "LONGTEXT"


@pytest.mark.asyncio
async def test_persisted_thinking_does_not_leak_into_llm_history(tmp_path: Path) -> None:
    """助手 thinking 单独提取用于落库展示，但绝不回填进 load_llm_history 上下文。"""
    from datetime import datetime, timezone

    from app.repositories.chat import RunExecution, StoredMessage
    from app.services.runs import load_llm_history, persisted_message_fields

    msg_with_reasoning = AIMessage(
        content="最终正文",
        additional_kwargs={"reasoning_content": "先分析再作答"},
    )
    fields = persisted_message_fields(msg_with_reasoning)
    assert fields["content"] == "最终正文"
    assert fields["thinking"] == "先分析再作答"

    execution = RunExecution(
        run_id="r1",
        user_id="u1",
        conversation_id="c1",
        action="send",
        created_at=datetime.now(timezone.utc),
        messages=(
            StoredMessage(1, "user", "问题", (), (), "", "", "completed"),
            StoredMessage(2, "assistant", "最终正文", (), (), "", "", "completed"),
        ),
        attachments={},
        latest_user_message_id=1,
    )
    history = await load_llm_history(execution, workspace_dir=tmp_path, text_budget=10000, vision=True)
    assert len(history) == 2
    assert "先分析再作答" not in str(history[1].content)
    assert history[1].additional_kwargs == {}
