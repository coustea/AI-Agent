"""通用 4 层 Agent Harness 回归：标准 OpenAI 载荷、RunExecutionMiddleware、原生工具与截断保护。"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from langchain.agents import create_agent
from langchain.agents.middleware.types import ModelRequest, ModelResponse, ToolCallRequest
from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_openai import ChatOpenAI
from langgraph.errors import GraphBubbleUp
from pydantic import Field

from app.agent.execution.contracts import (
    AgentRunContext,
    ChatPrincipal,
    LiveEvent,
    PersistMessage,
    RunResult,
    current_run_context,
    tool_scope,
)
from app.agent.execution.errors import OutputTruncatedError, classify_run_error
from app.agent.execution.history import build_history
from app.agent.execution.middleware import RunExecutionMiddleware
from app.agent.execution.stream import _StreamAccumulator, stream_graph
from app.agent.llm import ModelSpec, ReasoningChatOpenAI, create_chat_model
from app.agent.roles.tutor import build_tutor_agent
from app.agent.sandbox import AsyncLocalShellBackend, build_backend
from app.agent.tools.workspace import read_file
from app.chat_records import MessageHistory, MessageRow, text_blocks
from app.core.config import LLMSettings, settings
from tests.token_support import make_catalog, make_model_spec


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
        self.captured.append(list(messages))
        return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)


def _run_ctx(tmp_path: Path) -> AgentRunContext:
    """构造最小测试运行上下文。"""
    return AgentRunContext(
        principal=ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory"),
        cfg=settings,
    )


@pytest.mark.asyncio
async def test_first_step_openai_wire_payload_is_compact_clean_and_deterministic(tmp_path: Path) -> None:
    """真实抓包验证：首步载荷 <15KB、纯字符串消息、零宿主机路径泄露、零随机 lc_ UUID。"""
    captured_payloads: list[dict[str, Any]] = []

    class _WireCaptureModel(ReasoningChatOpenAI):
        async def _agenerate(self, messages: Any, stop: Any = None, run_manager: Any = None, **kwargs: Any) -> ChatResult:
            captured_payloads.append(self._get_request_payload(messages, stop=stop, **kwargs))
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="ok"))])

    principal = ChatPrincipal("u1", "c1", tmp_path / "work", tmp_path / "mem")
    principal.workspace_dir.mkdir(parents=True)
    principal.memory_dir.mkdir(parents=True)
    catalog = make_catalog()
    model = _WireCaptureModel(
        model="test/model",
        api_key="sk-test",
        base_url="http://127.0.0.1:9998/v1",
        streaming=False,
        reasoning_effort="high",
    )
    run_ctx = AgentRunContext(
        principal=principal,
        cfg=settings,
        model=catalog.resolve(),
        catalog=catalog,
        run_id="r1",
    )
    graph = build_tutor_agent(model, run_ctx)
    await graph.ainvoke({"messages": [HumanMessage(content="你好")]}, context=principal)

    payload = captured_payloads[0]
    raw_json = json.dumps(payload, ensure_ascii=False)
    assert len(raw_json.encode("utf-8")) < 15_000, f"payload too large: {len(raw_json.encode('utf-8'))} bytes"
    assert "lc_" not in raw_json
    assert "Host path mappings" not in raw_json
    assert str(settings.skills_dir.resolve()) not in raw_json
    assert str(principal.memory_dir.resolve()) not in raw_json
    assert isinstance(payload["messages"][0]["content"], str)
    assert isinstance(payload["messages"][1]["content"], str)


@pytest.mark.asyncio
async def test_read_file_reads_full_skill_and_reference_docs_in_one_call(tmp_path: Path) -> None:
    """原生 read_file 读取超 100 行技能参考文档单次完整返回，且对图片返回友好指引。"""
    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "mem")
    principal.workspace_dir.mkdir(parents=True)
    (principal.workspace_dir / "pic.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    backend = build_backend(principal, skills_dir=settings.skills_dir, shell_timeout=5)
    run_ctx = AgentRunContext(principal=principal, cfg=settings, backend=backend)

    with tool_scope(run_ctx):
        general = await read_file.ainvoke({"file_path": "/skills/academic-document-style/references/general.md"})
        figures = await read_file.ainvoke({"file_path": "/skills/academic-document-style/references/figures.md"})
        img_hint = await read_file.ainvoke({"file_path": "pic.png"})

    assert "next_offset=" not in general
    assert "next_offset=" not in figures
    assert "review(" in img_hint


@pytest.mark.asyncio
async def test_run_execution_middleware_guards_length_truncation_and_scope(tmp_path: Path) -> None:
    """RunExecutionMiddleware 统一绑定 tool_scope 并在 finish_reason=length 时抛出截断错误。"""
    run_ctx = _run_ctx(tmp_path)
    mw = RunExecutionMiddleware(run_ctx)

    tool_req = ToolCallRequest(
        tool_call={"id": "call-1", "name": "lookup", "args": {}},
        tool=None, state={}, runtime=None,  # type: ignore[arg-type]
    )

    async def tool_handler(_req: ToolCallRequest) -> ToolMessage:
        assert current_run_context() is run_ctx
        return ToolMessage(content="ok", tool_call_id="call-1", name="lookup")

    res = await mw.awrap_tool_call(tool_req, tool_handler)
    assert isinstance(res, ToolMessage) and res.status == "success"
    assert current_run_context() is None

    model_req = ModelRequest(
        model=ChatOpenAI(model="unit-test", api_key="k", base_url="http://127.0.0.1:1/v1"),
        messages=[], tools=[], state={},
    )

    async def truncated_handler(_req: ModelRequest) -> ModelResponse:
        return ModelResponse(result=[AIMessage(
            content="",
            tool_calls=[{"id": "c1", "name": "write_file", "args": {}}],
            response_metadata={"finish_reason": "length"},
        )])

    with pytest.raises(OutputTruncatedError):
        await mw.awrap_model_call(model_req, truncated_handler)
    code, msg, operational = classify_run_error(OutputTruncatedError("truncated"))
    assert code == "output_truncated" and operational and "上限" in msg

    normal_msg = AIMessage(content="完成", response_metadata={"finish_reason": "stop"})

    async def ok_model_handler(_req: ModelRequest) -> ModelResponse:
        return ModelResponse(result=[normal_msg])

    ok_resp = await mw.awrap_model_call(model_req, ok_model_handler)
    assert isinstance(ok_resp, ModelResponse) and ok_resp.result == [normal_msg]


@pytest.mark.asyncio
async def test_run_execution_middleware_emits_redacted_progress_and_args(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """观测层在工具开始与结束时发布脱敏有界参数、来源与退出码，且不把 GraphBubbleUp 标为 cancelled。"""
    events: list[dict[str, Any]] = []
    monkeypatch.setattr("app.agent.execution.middleware.get_stream_writer", lambda: events.append)
    mw = RunExecutionMiddleware(_run_ctx(tmp_path))

    search_req = ToolCallRequest(
        tool_call={"id": "call-search", "name": "search_knowledge", "args": {"query": "TCP"}},
        tool=None, state={}, runtime=None,  # type: ignore[arg-type]
    )

    async def search_handler(_req: ToolCallRequest) -> ToolMessage:
        return ToolMessage(
            content="Authorization: Bearer secret-token",
            tool_call_id="call-search",
            name="search_knowledge",
            artifact={"sources": [{"title": "笔记", "url": "https://example.test/a?key=secret"}]},
        )

    await mw.awrap_tool_call(search_req, search_handler)
    assert events[-1]["state"] == "completed"
    assert events[-1]["result"] == ""
    assert events[-1]["sources"] == [{"title": "笔记", "url": "https://example.test/a?[redacted]"}]

    events.clear()
    exec_req = ToolCallRequest(
        tool_call={"id": "call-exec", "name": "execute", "args": {"command": "echo hi"}},
        tool=None, state={}, runtime=None,  # type: ignore[arg-type]
    )

    async def exec_handler(_req: ToolCallRequest) -> ToolMessage:
        return ToolMessage(
            content=f"token=super-secret {'x' * 3000}",
            tool_call_id="call-exec",
            name="execute",
            status="error",
            artifact={"exit_code": 7},
        )

    await mw.awrap_tool_call(exec_req, exec_handler)
    assert events[-1]["state"] == "failed" and events[-1]["exit_code"] == 7
    assert "super-secret" not in events[-1]["result"] and len(events[-1]["result"]) <= 2000

    events.clear()
    todo_req = ToolCallRequest(
        tool_call={
            "id": "call-todo",
            "name": "write_todos",
            "args": {"todos": [{"content": "步骤 token=secret123", "status": "in_progress"}]},
        },
        tool=None, state={}, runtime=None,  # type: ignore[arg-type]
    )
    await mw.awrap_tool_call(todo_req, lambda _r: _ok_tool("call-todo"))
    assert "secret123" not in events[0]["args"]["todos"][0]["content"]

    events.clear()

    class _Bubble(GraphBubbleUp):
        pass

    async def bubble_handler(_req: ToolCallRequest) -> ToolMessage:
        raise _Bubble()

    with pytest.raises(_Bubble):
        await mw.awrap_tool_call(search_req, bubble_handler)
    assert [e["state"] for e in events] == ["running"]


async def _ok_tool(call_id: str) -> ToolMessage:
    """返回成功工具消息。"""
    return ToolMessage(content="ok", tool_call_id=call_id, name="t")


async def test_shell_backend_bounded_output(tmp_path: Path) -> None:
    """Shell 输出上限生效，工作区边界由后端守卫。"""
    shell = AsyncLocalShellBackend(root_dir=tmp_path, timeout=10, max_output_bytes=256)
    result = await shell.aexecute("python3 -c \"print('X' * 5000)\"")
    assert result.truncated is True and result.exit_code == 0
    assert len(result.output.encode("utf-8")) < 512


@pytest.mark.asyncio
async def test_stream_and_persistence_work_without_extra_middleware(tmp_path: Path) -> None:
    """极简图流式正文、PersistMessage 与终态正常产出。"""
    model = _BoundFakeModel(messages=iter([AIMessage(content="无观测回答")]))
    graph = create_agent(model=model, tools=[], middleware=[])
    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    outputs = [
        output async for output in stream_graph(
            graph, [HumanMessage(content="问题")], principal=principal, cfg=settings,
        )
    ]
    assert any(isinstance(item, LiveEvent) and item.name == "message" for item in outputs)
    persisted = [item for item in outputs if isinstance(item, PersistMessage)]
    assert persisted and persisted[-1].content_blocks == ({"type": "text", "text": "无观测回答"},)
    assert any(isinstance(item, RunResult) and item.status == "completed" for item in outputs)


def test_standard_chat_model_payload_uses_reasoning_effort() -> None:
    """按目录 reasoning_modes 透传或省略 reasoning_effort，无厂商私有字段。"""
    cfg = LLMSettings(base_url="http://127.0.0.1:9998/v1", api_key="sk-test")
    spec = make_model_spec()
    off_payload = create_chat_model(spec.id, streaming=True, reasoning="off", spec=spec, cfg=cfg)._get_request_payload(
        [HumanMessage(content="hello")]
    )
    assert off_payload["reasoning_effort"] == "none"
    assert "extra_body" not in off_payload and "extra_headers" not in off_payload

    high_payload = create_chat_model(spec.id, streaming=True, reasoning="high", spec=spec, cfg=cfg)._get_request_payload(
        [HumanMessage(content="hello")]
    )
    assert high_payload["reasoning_effort"] == "high"
    assert "reasoning" not in high_payload


def test_message_columns_use_expected_mysql_types() -> None:
    """MySQL 下 messages.thinking 必须用 LONGTEXT，content_blocks 使用 JSON 保存有序块。"""
    from sqlalchemy.dialects import mysql
    from app.models import Message

    dialect = mysql.dialect()
    assert Message.__table__.c.thinking.type.compile(dialect=dialect) == "LONGTEXT"
    assert Message.__table__.c.content_blocks.type.compile(dialect=dialect) == "JSON"


@pytest.mark.asyncio
async def test_build_history_keeps_thinking_only_for_active_turn_tool_calls(tmp_path: Path) -> None:
    """已完成历史轮不携带 reasoning_content，仅当前活动轮的工具调用链保留思考文本且全为纯 str。"""
    msg_with_reasoning = AIMessage(content="最终正文", additional_kwargs={"reasoning_content": "先分析再作答"})
    acc = _StreamAccumulator(initial_messages=[])
    outputs = acc.handle_updates((), {"model": {"messages": [msg_with_reasoning]}})
    assert outputs[0].content_blocks == ({"type": "text", "text": "最终正文"},)
    assert outputs[0].thinking == "先分析再作答"

    history_data = MessageHistory(
        messages=(
            MessageRow(id=1, turn_id=1, role="user", content_blocks=text_blocks("第一轮")),
            MessageRow(id=2, turn_id=1, role="assistant", content_blocks=text_blocks("旧答复"), thinking="旧思考"),
            MessageRow(id=3, turn_id=2, role="user", content_blocks=text_blocks("第二轮")),
            MessageRow(
                id=4, turn_id=2, role="assistant", content_blocks=text_blocks(""),
                thinking="当前轮工具思考",
                tool_calls=({"id": "c1", "name": "ls", "args": {}},),
            ),
            MessageRow(id=5, turn_id=2, role="tool", content_blocks=text_blocks("a.txt"), tool_call_id="c1", tool_name="ls"),
        ),
        attachments={},
        turn_id=2,
    )
    history = await build_history(history_data, workspace_dir=tmp_path, text_budget=10000, vision=True)
    assert len(history) == 5
    assert isinstance(history[0].content, str) and history[0].content == "第一轮"
    assert "reasoning_content" not in history[1].additional_kwargs
    assert history[3].additional_kwargs["reasoning_content"] == "当前轮工具思考"
    assert isinstance(history[4].content, str) and history[4].content == "a.txt"
