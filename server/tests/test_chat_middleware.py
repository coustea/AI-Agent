"""有效上下文、工具结果、调用观测与生产装配的隔离回归测试。"""

from __future__ import annotations

from unittest.mock import patch

import asyncio
import hashlib
import json
import os
from copy import deepcopy
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from tests.conftest import workspace_backend
from langchain.agents import create_agent
from langchain.agents.middleware import AgentMiddleware, ToolErrorMiddleware
from langchain.agents.middleware.types import (
    AgentState,
    ExtendedModelResponse,
    ModelRequest,
    ModelResponse,
    ToolCallRequest,
)
from langchain_core.language_models.fake_chat_models import (
    FakeMessagesListChatModel,
    GenericFakeChatModel,
)
from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.tools import ToolException, tool
from langgraph.errors import GraphBubbleUp
from langgraph.runtime import Runtime
from langgraph.types import Command
from sqlmodel.ext.asyncio.session import AsyncSession

from app.agent.runtime.contracts import AgentRunContext, ChatPrincipal, RunOutcome, StreamEvent
from app.agent.harness.middleware.filesystem import WorkspaceFilesystemMiddleware
from app.agent.harness.context.images import encode_model_messages
from app.agent.harness.context.messages import project_reasoning, snapshot_messages
from app.agent.harness.middleware.model_input import ModelInputMiddleware
from app.agent.harness.metrics import emit_context_metrics, emit_usage_metrics
from app.agent.harness.context.tokens import (
    count_context_tokens,
    estimate_context,
)
from app.agent.harness.middleware.tool_guard import FileMutationMiddleware, ShellGuardMiddleware
from app.agent.runtime.errors import format_tool_error
from app.agent.runtime.model import ReasoningChatOpenAI, build_chat_model
from app.agent.runtime.contracts import ChatPrincipal
from app.agent.runtime.backend import build_backend
from app.core.config import settings


class BoundModel(GenericFakeChatModel):
    """允许官方 Agent 绑定工具的隔离模型。"""

    disable_streaming: bool = True

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        """保留脚本式响应，避免调用外部模型。"""
        return self


def test_context_counter_accepts_framework_message_representations() -> None:
    """摘要计数器接受框架声明的消息格式与单次迭代器，统计口径与原生消息一致。"""
    native = [SystemMessage(content="规则"), HumanMessage(content="问题"), AIMessage(content="回答")]
    messages = iter(
        [{"role": "system", "content": "规则"}, ("user", "问题"), AIMessage(content="回答")]
    )
    assert count_context_tokens(messages) == count_context_tokens(native)
    assert list(messages) == []
    assert count_context_tokens(iter(["问题"])) == count_context_tokens([HumanMessage(content="问题")])


@pytest.mark.parametrize("field", ["reasoning_content", "reasoning"])
def test_context_counter_counts_both_vendor_reasoning_fields(field: str) -> None:
    """两种供应商推理字段使用同一统计口径，跨到下一条用户消息后不再回传旧推理。"""
    message = AIMessage(content="回答", additional_kwargs={field: "推理" * 100})
    plain = AIMessage(content="回答")
    question = HumanMessage(content="问题")
    assert count_context_tokens([question, message]) > count_context_tokens([question, plain])
    assert count_context_tokens(project_reasoning([message, question], "")) == count_context_tokens([plain, question])


@pytest.mark.parametrize("enabled", [False, True])
def test_search_tool_registration_obeys_configuration(
    tmp_path: Path, enabled: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """系统装配按全局搜索配置注册工具，不接受外部任意工具参数。"""
    from app.agent.roles.tutor import build_tutor_agent
    from app.agent.tools.search import get_search_client, web_search
    cfg = replace(settings, search=replace(settings.search, api_key="test-only" if enabled else ""))
    monkeypatch.setattr("app.agent.roles.tutor.settings", cfg)
    monkeypatch.setattr("app.agent.tools.search.settings", cfg)
    local_cfg = replace(settings, skills_dir=tmp_path / "skills")
    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    graph = build_tutor_agent(BoundModel(messages=iter([])), AgentRunContext(principal, local_cfg))
    tools = graph.nodes["tools"].bound.tools_by_name
    assert ("web_search" in tools) == enabled
    if enabled:
        assert tools["web_search"] is web_search
    else:
        with pytest.raises(ToolException, match="联网搜索未配置"):
            get_search_client()


async def test_disabled_agent_does_not_build_tutor_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """模型未启用时在运行入口明确拒绝执行，不把空客户端传入图构建器。"""
    from app.agent.roles import tutor as module

    def disabled_model(cfg: Any) -> None:
        """模拟未配置文本模型的正常启动状态。"""
        return None

    monkeypatch.setattr(module, "build_chat_model", disabled_model)
    agent = module.TutorAgent()
    assert not agent.enabled
    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    backend = build_backend(principal, skills_dir=tmp_path / 'skills', shell_timeout=2, role='tutor')
    with pytest.raises(RuntimeError, match="对话能力未启用"):
        _ = [
            event
            async for event in agent.stream_run([], principal=principal)
        ]


@pytest.mark.parametrize("enable_thinking", [False, True])
async def test_agent_selects_model_for_current_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, enable_thinking: bool
) -> None:
    """每轮只配置一次模型，主子 Agent 与摘要共用该模型。"""
    from deepagents.middleware import subagents

    from app.agent.roles import explorer, worker
    from app.agent.roles import tutor as module
    from app.agent.harness.middleware.summary import build_summary_middleware

    models = {
        enabled: BoundModel(messages=iter([AIMessage(content=f"thinking={enabled}")] * 2))
        for enabled in (False, True)
    }
    factory = Mock(return_value=models[False])
    monkeypatch.setattr(module, "build_chat_model", factory)

    def configure(model: Any, cfg: Any, *, enable_thinking: bool) -> BoundModel:
        """为本轮选择思考参数，验证复用的底层模型。"""
        assert model is models[False]
        return models[enable_thinking]

    configure_mock = Mock(side_effect=configure)
    monkeypatch.setattr(module, "configure_model_thinking", configure_mock)
    graph_builder = Mock(wraps=module.build_tutor_agent)
    monkeypatch.setattr(module, "build_tutor_agent", graph_builder)
    summary_builder = Mock(wraps=build_summary_middleware)
    for agent_module in (module, explorer, worker):
        monkeypatch.setattr(agent_module, "build_summary_middleware", summary_builder)
    main_builder = Mock(wraps=module.create_agent)
    subagent_builder = Mock(wraps=subagents.create_agent)
    monkeypatch.setattr(module, "create_agent", main_builder)
    monkeypatch.setattr(subagents, "create_agent", subagent_builder)
    skills = tmp_path / "skills"
    skills.mkdir()
    agent = module.TutorAgent(cfg=replace(settings, skills_dir=skills))
    assert agent.enabled
    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2, role='tutor')
    messages = [HumanMessage(content="问题")]
    for _ in range(2):
        outcome: RunOutcome | None = None
        events = []
        async for item in agent.stream_run(messages, principal=principal, enable_thinking=enable_thinking):
            if isinstance(item, RunOutcome):
                outcome = item
            else:
                events.append(item)
        assert events
        assert outcome is not None and outcome.final_message is not None
        assert outcome.final_message.content == f"thinking={enable_thinking}"
    factory.assert_called_once_with(agent.cfg)
    assert agent.model is models[False]
    assert configure_mock.call_count == 2
    assert len(graph_builder.call_args_list) == 2
    for call in graph_builder.call_args_list:
        assert len(call.args) == 2 and call.args[0] is models[enable_thinking]
    assert main_builder.call_count == 2 and subagent_builder.call_count == 4
    for call in main_builder.call_args_list:
        assert call.kwargs["model"] is models[enable_thinking]
    for call in subagent_builder.call_args_list:
        assert call.args[0] is models[enable_thinking]
    assert [call.kwargs["name"] for call in summary_builder.call_args_list] == [
        "explorer", "worker", "tutor",
    ] * 2
    for call in summary_builder.call_args_list:
        assert len(call.args) == 1 and call.args[0] is models[enable_thinking]


@pytest.mark.parametrize("subagent_type", ["explorer", "worker"])
async def test_delegation_does_not_inherit_parent_private_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, subagent_type: str,
) -> None:
    """通过真实 task 调用确认子代理不继承主代理记忆、摘要会话和模型额度状态。"""
    from deepagents.middleware import subagents

    from app.agent.roles.tutor import build_tutor_agent

    child_states: list[dict[str, Any]] = []
    child_contexts: list[ChatPrincipal] = []

    class CaptureState(AgentMiddleware):
        """在子代理中间件执行前记录框架实际传入的状态。"""

        async def abefore_agent(self, state: AgentState, runtime: Runtime) -> None:
            """观测初始状态，不修改子代理的执行结果。"""
            child_states.append(dict(state))
            child_contexts.append(runtime.context)

    def capture(*args: Any, **kwargs: Any) -> Any:
        """只为真实子图附加状态观测器，保留原有装配和执行。"""
        kwargs["middleware"] = [CaptureState(), *kwargs["middleware"]]
        return create_agent(*args, **kwargs)

    monkeypatch.setattr(subagents, "create_agent", capture)
    skills = tmp_path / "skills"
    skills.mkdir()
    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2, role='tutor')
    model = BoundModel(messages=iter([
        AIMessage(
            content="",
            tool_calls=[{
                "id": "delegate", "name": "task",
                "args": {"subagent_type": subagent_type, "description": "检查工作区"},
            }],
        ),
        AIMessage(content="子代理完成"),
        AIMessage(content="主代理完成"),
    ]))
    private_state = {
        "memory_contents": {"parent-only": "父代理个人记忆"},
        "_summarization_session_id": "parent-session",
        "thread_model_call_count": 7,
        "run_model_call_count": 7,
    }
    cfg = replace(settings, skills_dir=skills)
    run_ctx = AgentRunContext(principal=principal, cfg=cfg)
    graph = build_tutor_agent(model, run_ctx)
    state = await graph.ainvoke(
        {"messages": [HumanMessage(content="检查工作区")], **private_state}, context=principal
    )
    assert len(child_states) == 1
    assert not private_state.keys() & child_states[0].keys()
    assert child_contexts == [principal]
    assert state["messages"][-1].content == "主代理完成"


@pytest.mark.parametrize(
    ("command", "denied"),
    [
        ("rm -rf /", True),
        ("sudo ls", True),
        ("echo x > /dev/sda", True),
        ("echo sudo", False),
        ("touch sudo.txt", False),
        ("rm -rf ./build", False),
        ("cat $SKILLS_DIR/demo/SKILL.md 2>&1", False),
        ("python3 script.py >/dev/null", False),
    ],
)
async def test_guard_only_prechecks_and_preserves_calls(command: str, denied: bool, guard: FileMutationMiddleware) -> None:
    """预检只拦明显误操作，违规调用不会到达真实工具。"""
    guard = ShellGuardMiddleware()
    request = ToolCallRequest(
        tool_call={"name": "execute", "id": "c1", "args": {"command": command}},
        tool=None,
        state={},
        runtime=None,
    )
    calls = []
    original = ToolMessage(
        content="ok", name="execute", tool_call_id="c1", artifact={"exit_code": 0}
    )

    async def execute(req: ToolCallRequest) -> ToolMessage:
        """记录实际执行次数。"""
        calls.append(req)
        return original

    result = await guard.awrap_tool_call(request, execute)
    assert len(calls) == (0 if denied else 1)
    assert result.tool_call_id == "c1"
    assert result.status == ("error" if denied else "success")
    if not denied:
        assert result is original


@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("read_file", {"command": "sudo ls"}),
        ("execute", {}),
        ("execute", {"command": None}),
        ("execute", {"command": 42}),
        ("execute", {"command": ["sudo", "ls"]}),
    ],
)
async def test_guard_leaves_other_tools_and_invalid_parameters_to_handler(
    name: str, args: dict[str, Any], guard: FileMutationMiddleware) -> None:
    """护栏只解析合法字符串命令，不改变其他工具或框架参数校验入口。"""
    request = ToolCallRequest(
        tool_call={"name": name, "id": "c1", "args": args},
        tool=None,
        state={},
        runtime=None,
    )

    async def validate(received: ToolCallRequest) -> ToolMessage:
        """确认原始请求被透传至下游校验入口。"""
        assert received is request
        raise ToolException("由工具 Schema 校验")

    with pytest.raises(ToolException, match="由工具 Schema 校验"):
        await guard.awrap_tool_call(request, validate)


async def test_tokens_count_effective_request_without_state_usage_anchors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """系统提示、完整 Schema、正文、摘要、参数和结果都按同一估算口径统计。"""
    from app.agent.harness import metrics as metrics_mod

    frames: list[dict[str, Any]] = []
    context_logs: list[str] = []
    monkeypatch.setattr(metrics_mod, "get_stream_writer", lambda: frames.append)
    monkeypatch.setattr(metrics_mod, "get_config", lambda: {})

    @tool
    def lookup(topic: str) -> str:
        """查询给定主题。"""
        return topic

    messages = [
        HumanMessage(content="历史摘要", additional_kwargs={"lc_source": "summarization"}),
        HumanMessage(content="解释 paging 和页表"),
        AIMessage(
            content="处理中",
            tool_calls=[{"id": "c1", "name": "lookup", "args": {"topic": "虚拟内存"}}],
            additional_kwargs={"reasoning_content": "分析页表"},
        ),
        ToolMessage(content="结果内容", tool_call_id="c1", name="lookup"),
    ]
    request = ModelRequest(
        model=FakeMessagesListChatModel(responses=[AIMessage(content="ok")]),
        messages=messages,
        tools=[lookup],
        system_message=SystemMessage(content="动态提示词"),
        state={"context_tokens": 999999},
        runtime=None,
    )
    expected = estimate_context(messages, tools=[lookup], system_message=request.system_message)
    assert all(value > 0 for value in expected.values())
    assert sum(expected.values()) == count_context_tokens(
        messages, tools=[lookup], system_message=request.system_message
    )
    verbose_schema = {
        "type": "function",
        "function": {
            "name": "lookup",
            "description": "查询",
            "parameters": {
                "type": "object",
                "properties": {"topic": {"type": "string", "enum": ["中文内容" * 100]}},
            },
        },
    }
    assert (
        estimate_context([], tools=[verbose_schema])["tools"]
        > estimate_context([], tools=[lookup])["tools"]
    )
    from app.agent.harness import metrics as metrics_mod

    for usage in ({"input_tokens": 800, "output_tokens": 120, "total_tokens": 920}, None):
        from app.agent.harness import metrics
        monkeypatch.setattr(metrics, "get_stream_writer", lambda: frames.append)
        monkeypatch.setattr(metrics, "get_config", lambda: {"metadata": {}})
        emit_context_metrics(
            "tutor",
            estimate_context(request.messages, system_message=request.system_message, tools=request.tools),
            call_id="c-metric", details={},
        )
        emit_usage_metrics("tutor", usage, call_id="c-metric")
        context = next(frame for frame in reversed(frames) if frame["type"] == "context")
        assert context["context_tokens"] == sum(expected.values())
        assert context["context_breakdown"] == expected
        if usage:
            assert frames[-1]["type"] == "usage" and frames[-1]["usage"] == usage
        else:
            assert frames[-1]["type"] == "context"
    assert request.state == {"context_tokens": 999999}


async def test_token_stream_preserves_other_middleware_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ModelTraceMiddleware 统计不创建 State 更新，框架照常合并外层 Command。"""
    from app.agent.harness.middleware.trace import ModelTraceMiddleware

    class MarkState(AgentMiddleware):
        """用消息 reducer 验证 Command 没有被统计覆盖。"""

        async def awrap_model_call(
            self, request: ModelRequest, handler: Any
        ) -> ExtendedModelResponse:
            """附加独立消息更新。"""
            response = await handler(request)
            return ExtendedModelResponse(
                model_response=response,
                command=Command(update={"messages": [SystemMessage(content="附加标记")]}),
            )

    principal = ChatPrincipal("u", "c", tmp_path / "ws", tmp_path / "mem")
    graph = create_agent(
        model=BoundModel(messages=iter([AIMessage(content="完成")])),
        middleware=[
            MarkState(),
            ModelInputMiddleware("tutor", workspace_backend(principal.workspace_dir)),
            ModelTraceMiddleware("tutor", principal=principal),
        ],
    )
    output = await graph.ainvoke({"messages": [HumanMessage(content="问题")]})
    assert [message.content for message in output["messages"]] == ["问题", "完成", "附加标记"]
    assert "context_tokens" not in output


def test_reasoning_chat_openai_extraction_and_current_turn_roundtrip() -> None:
    """验证 ReasoningChatOpenAI 提取流式/非流式思考文本，且仅在当前轮回传 reasoning_content。"""
    client = ReasoningChatOpenAI(
        model="demo-model", api_key="test-key", base_url="http://127.0.0.1:9999/v1",
        model_source="current",
    )

    chunk1 = client._convert_chunk_to_generation_chunk(
        {
            "choices": [
                {"delta": {"role": "assistant", "content": "", "reasoning_content": "先分析"}}
            ]
        },
        AIMessageChunk,
        None,
    )
    chunk2 = client._convert_chunk_to_generation_chunk(
        {"choices": [{"delta": {"role": "assistant", "content": "", "reasoning": "再总结"}}]},
        AIMessageChunk,
        None,
    )
    assert chunk1 is not None and chunk2 is not None
    merged = chunk1.message + chunk2.message
    assert merged.additional_kwargs["reasoning_content"] == "先分析"
    assert merged.additional_kwargs["reasoning"] == "再总结"

    non_stream = client._create_chat_result(
        {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "答案",
                        "reasoning_content": "完整推理",
                    },
                    "finish_reason": "stop",
                }
            ]
        }
    )
    assert non_stream.generations[0].message.additional_kwargs["reasoning_content"] == "完整推理"

    old_ai = AIMessage(content="旧回答", additional_kwargs={"reasoning_content": "旧推理"})
    cur_tool_ai = AIMessage(
        content="",
        tool_calls=[{"id": "t1", "name": "web_search", "args": {"query": "gdp"}}],
        additional_kwargs={"reasoning_content": "当前轮推理"}, response_metadata={"model_source": "current"},
    )
    payload = client._get_request_payload(project_reasoning(
        [
            HumanMessage(content="旧问题"),
            old_ai,
            HumanMessage(content="新问题"),
            cur_tool_ai,
            ToolMessage(content="结果", tool_call_id="t1", name="web_search"),
        ], "current"
    ))
    assert "reasoning_content" not in payload["messages"][1]
    assert payload["messages"][3]["reasoning_content"] == "当前轮推理"


@pytest.mark.parametrize(
    "error_type,recoverable",
    [
        (ToolException, True),
        (FileNotFoundError, True),
        (PermissionError, True),
        (ValueError, True),
        (RuntimeError, False),
        (TypeError, False),
        (OSError, False),
        (TimeoutError, False),
        (asyncio.CancelledError, False),
        (GraphBubbleUp, False),
    ],
)
async def test_tool_error_classification(
    tmp_path: Path, error_type: type[BaseException], recoverable: bool
) -> None:
    """仅转换明确可恢复的参数和文件错误，系统故障及取消继续传播。"""
    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    request = ToolCallRequest(
        tool_call={"id": "c", "name": "read_file", "args": {}}, tool=None, state={}, runtime=None
    )

    async def fail(request: ToolCallRequest) -> ToolMessage:
        """模拟工具边界异常。"""
        raise error_type(f"{principal.workspace_dir}/file password=secret")

    middleware = ToolErrorMiddleware(on_error=format_tool_error)
    if recoverable:
        result = await middleware.awrap_tool_call(request, fail)
        assert result.status == "error" and result.tool_call_id == "c"
        assert (
            "password=secret" in result.content and str(principal.workspace_dir) in result.content
        )
    else:
        with pytest.raises(error_type):
            await middleware.awrap_tool_call(request, fail)


@pytest.mark.parametrize("tuple_update", [False, True])
async def test_command_and_artifact_metadata_preserved(tmp_path: Path, tuple_update: bool) -> None:
    """整理 ToolMessage 和 Command 时保留 artifact、控制字段及重复更新，并标记 execute 错误状态。"""
    skills = tmp_path / "skills"
    skills.mkdir()
    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2, role='tutor')
    fs_middleware = WorkspaceFilesystemMiddleware(backend=backend, role='tutor', max_execute_timeout=10, tool_token_limit_before_evict=4096)
    original = ToolMessage(
        content=f"{principal.workspace_dir}/out.txt",
        name="execute",
        tool_call_id="c",
        artifact={"exit_code": 3},
    )
    update = (
        [("messages", [original]), ("marker", 1), ("marker", 2)]
        if tuple_update
        else {"messages": [original], "marker": 1}
    )
    command = Command(update=update, goto="next", graph=Command.PARENT)
    request = ToolCallRequest(
        tool_call={"id": "c", "name": "execute", "args": {}}, tool=None, state={}, runtime=None
    )

    async def handle(request: ToolCallRequest) -> Command:
        """返回官方原生状态更新。"""
        return command

    fs_middleware._tool_token_limit_before_evict = None
    result = await fs_middleware.awrap_tool_call(request, handle)
    assert result.goto == "next" and result.graph == Command.PARENT
    messages = result.update[0][1] if tuple_update else result.update["messages"]
    assert messages[0].content == original.content and messages[0].status == "success"
    assert messages[0].artifact == original.artifact
    assert str(principal.workspace_dir) in original.content
    if tuple_update:
        assert result.update[-2:] == [("marker", 1), ("marker", 2)]


@pytest.mark.parametrize("phase", ["model", "tool"])
@pytest.mark.parametrize("outcome", ["completed", "failed", "cancelled"])
async def test_trace_lifecycle_wait_cleanup_and_single_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str, outcome: str
) -> None:
    """每次调用只有一个等待任务和终态，异常及取消均清理计时任务。"""
    from app.agent.harness import metrics as metrics_mod
    from app.agent.harness.middleware import trace as module

    events = []
    monkeypatch.setattr(module, "get_stream_writer", lambda: events.append)
    monkeypatch.setattr(metrics_mod, "get_stream_writer", lambda: events.append)
    meta = {"metadata": {"langgraph_step": 3, "lc_subagent_tool_call_id": "task1"}}
    monkeypatch.setattr(module, "get_config", lambda: meta)
    monkeypatch.setattr(metrics_mod, "get_config", lambda: meta)
    principal = ChatPrincipal("u", "c", tmp_path, tmp_path / "mem")
    trace = (
        module.ModelTraceMiddleware("worker", principal=principal)
        if phase == "model"
        else module.ToolTraceMiddleware("worker", principal=principal)
    )
    request = (
        ModelRequest(
            model=FakeMessagesListChatModel(responses=[AIMessage(content="ok")]),
            messages=[],
            state={},
            runtime=None,
        )
        if phase == "model"
        else ToolCallRequest(
            tool_call={"name": "execute", "id": "tool1", "args": {"command": "echo ok"}},
            tool=None,
            state={},
            runtime=None,
        )
    )

    async def handle(request: Any) -> Any:
        """产生等待、错误或取消。"""
        await asyncio.sleep(0.015)
        if outcome == "failed":
            raise RuntimeError("unexpected error")
        if outcome == "cancelled":
            raise asyncio.CancelledError()
        return (
            ModelResponse(result=[AIMessage(content="ok")])
            if phase == "model"
            else ToolMessage(content="ok", tool_call_id="tool1", name="execute")
        )

    if phase == "model":
        prepare = ModelInputMiddleware("worker", workspace_backend(principal.workspace_dir))
        invoke = partial(prepare.awrap_model_call, request, partial(trace.awrap_model_call, handler=handle))
    else:
        invoke = partial(trace.awrap_tool_call, request, handle)
    if outcome == "completed":
        await invoke()
    else:
        with pytest.raises(RuntimeError if outcome == "failed" else asyncio.CancelledError):
            await invoke()
    progress_events = [e for e in events if e.get("type") == "progress"]
    before = len(progress_events)
    await asyncio.sleep(0.015)
    assert len([e for e in events if e.get("type") == "progress"]) == before
    assert sum(event["state"] != "running" for event in progress_events) == 1
    assert progress_events[-1]["state"] == outcome and all(
        event["parent_call_id"] == "task1" for event in progress_events
    )


@pytest.mark.parametrize("tool_count", [0, 3, 38, 40])
async def test_production_graph_model_quota_and_chunked_files(
    tmp_path: Path, tool_count: int
) -> None:
    """真实图可完成 38 次工具调用；持续决策由模型额度而非错误的图步数截断。"""
    from langchain.agents.middleware.model_call_limit import ModelCallLimitExceededError

    from app.agent.roles.tutor import TutorAgent

    skills = tmp_path / "skills"
    skills.mkdir()
    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "mem")
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2, role='tutor')
    (principal.memory_dir / "AGENTS.md").write_text("学习者")
    cfg = replace(settings, skills_dir=skills, agent=replace(settings.agent, execution=replace(settings.agent.execution, max_model_calls=40)))
    responses = []
    for i in range(tool_count):
        content = "".join(str(j) + "\n" for j in range(i + 1))
        name, args = "write_file", {"file_path": "/out.txt", "content": content}
        responses.append(
            AIMessage(content="", tool_calls=[{"name": name, "id": f"c{i}", "args": args}])
        )
    responses.append(AIMessage(content="完成", id="full-native"))

    class Fake(FakeMessagesListChatModel):
        """支持绑定工具的有序假模型。"""

        def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
            """直接使用脚本响应。"""
            return self

    with patch("app.agent.roles.tutor.build_chat_model", return_value=Fake(responses=responses)):
        agent = TutorAgent(cfg=cfg)
    outcome: RunOutcome | None = None
    if tool_count == 40:
        async for item in agent.stream_run([HumanMessage(content='写文件')], principal=principal):
            if isinstance(item, RunOutcome):
                outcome = item
        assert outcome is not None and outcome.status == "failed"
        assert isinstance(outcome.exception, ModelCallLimitExceededError)
    else:
        events = []
        async for item in agent.stream_run([HumanMessage(content='写文件')], principal=principal):
            if isinstance(item, RunOutcome):
                outcome = item
            elif isinstance(item, StreamEvent):
                events.append((item.name, item.data))
        assert outcome is not None and outcome.final_message.id == "full-native"
        tool_events = [
            data for kind, data in events if kind == "progress" and data["phase"] == "tool"
        ]
        for i in range(tool_count):
            lifecycle = [data["state"] for data in tool_events if data["call_id"] == f"c{i}"]
            assert lifecycle == ["running", "completed"]
    if tool_count:
        assert len((principal.workspace_dir / "out.txt").read_text().splitlines()) == tool_count


async def test_production_parallel_subagents_have_progress_and_separate_usage(
    tmp_path: Path,
) -> None:
    """并行子代理进度具有关联，正文和 usage 不污染主回答。"""
    from app.agent.roles.tutor import TutorAgent

    model = BoundModel(
        messages=iter(
            [
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "id": "explore",
                            "name": "task",
                            "args": {"subagent_type": "explorer", "description": "阅读资料"},
                        },
                        {
                            "id": "work",
                            "name": "task",
                            "args": {"subagent_type": "worker", "description": "检查文件"},
                        },
                    ],
                ),
                AIMessage(
                    content="子代理结果一",
                    usage_metadata={
                        "input_tokens": 900,
                        "output_tokens": 100,
                        "total_tokens": 1000,
                    },
                ),
                AIMessage(
                    content="子代理结果二",
                    usage_metadata={
                        "input_tokens": 900,
                        "output_tokens": 100,
                        "total_tokens": 1000,
                    },
                ),
                AIMessage(
                    content="最终回答",
                    usage_metadata={"input_tokens": 7, "output_tokens": 3, "total_tokens": 10},
                ),
            ]
        )
    )
    skills = tmp_path / "skills"
    skills.mkdir()
    principal = ChatPrincipal("u", "c", tmp_path / "ws", tmp_path / "mem")
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2, role='tutor')
    (principal.memory_dir / "AGENTS.md").write_text("学习者")
    with patch("app.agent.roles.tutor.build_chat_model", return_value=model):
        agent = TutorAgent(cfg=replace(settings, skills_dir=skills))
    outcome: RunOutcome | None = None
    events = []
    async for item in agent.stream_run([HumanMessage(content='问题')], principal=principal):
        if isinstance(item, RunOutcome):
            outcome = item
        elif isinstance(item, StreamEvent):
            events.append((item.name, item.data))
    assert outcome is not None and outcome.total_tokens == 2010 and outcome.final_message.content == "最终回答"
    assert "子代理结果" not in "".join(data["text"] for kind, data in events if kind == "message")
    progress = [data for kind, data in events if kind == "progress"]
    assert {data["agent"] for data in progress} == {"tutor", "explorer", "worker"}
    assert {data["parent_call_id"] for data in progress if data["agent"] != "tutor"} == {
        "explore",
        "work",
    }
    starts = {
        (data["agent"], data["call_id"])
        for data in progress
        if data["state"] == "running" and data["elapsed_ms"] == 0
    }
    ends = {(data["agent"], data["call_id"]) for data in progress if data["state"] == "completed"}
    assert starts == ends and len(starts) == 6


@pytest.mark.parametrize("agent_name", ["tutor", "worker"])
async def test_production_agent_reuses_host_toolchain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agent_name: str
) -> None:
    """主子代理通过真实 Shell 复用宿主命令、HOME 与配置，局部 export 不跨调用。"""
    from app.agent.roles.tutor import TutorAgent
    from app.agent.harness.middleware import trace as trace_module

    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    skills = tmp_path / "skills"
    skills.mkdir()
    toolchain = tmp_path / "toolchain"
    toolchain.mkdir()
    command = toolchain / "chat-env-test-command"
    command.write_text(
        '#!/bin/bash\nprintf "dependency-ready\\n"\n', encoding="utf-8",
    )
    command.chmod(0o755)
    host_home = tmp_path / "host-home"
    monkeypatch.setenv("PATH", f"{toolchain}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("HOME", str(host_home))
    monkeypatch.delenv("WORKSPACE", raising=False)
    backend = build_backend(principal, skills_dir=skills, shell_timeout=10, role='tutor')
    (principal.memory_dir / "AGENTS.md").write_text("学习者", encoding="utf-8")
    commands = [
        f'test "$HOME" = "{host_home}" && test -z "$WORKSPACE" && chat-env-test-command',
        'export MENTORLY_SHELL_LOCAL=changed; chat-env-test-command > output/verified.txt',
        'test -z "${MENTORLY_SHELL_LOCAL+x}" && chat-env-test-command && cat output/verified.txt',
    ]
    responses = [
        AIMessage(
            content="",
            tool_calls=[{"id": f"env-{i}", "name": "execute", "args": {"command": cmd}}],
        )
        for i, cmd in enumerate(commands)
    ]
    responses.append(AIMessage(content="已复用系统工具并完成验证"))
    if agent_name == "worker":
        responses.insert(
            0,
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "delegate-env",
                        "name": "task",
                        "args": {"subagent_type": "worker", "description": "复用已有工具并验证"},
                    }
                ],
            ),
        )
        responses.append(AIMessage(content="已复用系统工具并完成验证"))
    logs: list[tuple[str, str, str]] = []

    def capture_log(self: Any, action: str, detail: str = "", **kwargs: Any) -> None:
        """收集实际工具调用日志，确认主子代理均使用相同执行链路。"""
        if kwargs.get("phase") == "tool" and kwargs.get("name") == "execute":
            logs.append((self.agent_name, action, detail))

    monkeypatch.setattr(trace_module._TraceEmitter, "log", capture_log)
    outcome: RunOutcome | None = None
    with patch("app.agent.roles.tutor.build_chat_model", return_value=BoundModel(messages=iter(responses))):
        agent = TutorAgent(cfg=replace(settings, skills_dir=skills))
    events = []
    async for item in agent.stream_run([HumanMessage(content='复用系统工具完成任务')], principal=principal):
        if isinstance(item, RunOutcome):
            outcome = item
        elif isinstance(item, StreamEvent):
            events.append((item.name, item.data))
    progress = [
        data
        for kind, data in events
        if kind == "progress" and data["name"] == "execute" and data["state"] != "running"
    ]
    assert [data["state"] for data in progress] == ["completed", "completed", "completed"]
    assert {data["agent"] for data in progress} == {agent_name}
    assert {data["parent_call_id"] for data in progress} == (
        {"delegate-env"} if agent_name == "worker" else {None}
    )
    assert "dependency-ready" in progress[0]["result"] and "dependency-ready" in progress[2]["result"]
    start_logs = [entry for entry in logs if entry[1] == "开始"]
    terminal_logs = [entry for entry in logs if entry[1].startswith(("完成", "失败"))]
    assert len(start_logs) == len(terminal_logs) == 3
    for cmd, data, (name, _, start_detail), (_, action, detail) in zip(
        commands, progress, start_logs, terminal_logs
    ):
        assert name == agent_name and json.loads(start_detail.removeprefix("args="))["command"] == cmd
        assert trace_module.duration(data["elapsed_ms"]).replace(" ", "") in action
        assert detail == f"结果：{data['result']}"
    assert (principal.workspace_dir / "output/verified.txt").read_text() == "dependency-ready\n"
    assert outcome is not None and outcome.final_message.content == "已复用系统工具并完成验证"
    assert not (principal.workspace_dir / ".home").exists()
    assert not (principal.workspace_dir / ".venv").exists()


async def test_production_stack_uses_official_context_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """检查真正编译的主子图，确保各角色中间件只有一份且双轴顺序正确。"""
    from deepagents.middleware import subagents

    from app.agent.roles import tutor as module

    stacks = {}
    prompts: dict[str, str] = {}
    tools_by_name: dict[str, set[str]] = {}

    def capture(*args: Any, **kwargs: Any) -> Any:
        """保留真实框架装配，并收集实际中间件列表。"""
        assert kwargs["name"] not in stacks, "同一代理图不应重复编译"
        stacks[kwargs["name"]] = kwargs["middleware"]
        prompts[kwargs["name"]] = kwargs["system_prompt"]
        tools_by_name[kwargs["name"]] = {tool.name for tool in kwargs.get("tools", [])}
        return create_agent(*args, **kwargs)

    @tool
    def fake_mcp(value: str) -> str:
        """模拟动态发现的外部 MCP 工具。"""
        return value

    monkeypatch.setattr(module, "create_agent", capture)
    monkeypatch.setattr(subagents, "create_agent", capture)
    skills = tmp_path / "skills"
    skills.mkdir()
    principal = ChatPrincipal("u", "c", tmp_path / "ws", tmp_path / "mem")
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2, role='tutor')
    (principal.memory_dir / "AGENTS.md").write_text("MEMORY-ONLY-ON-DEMAND")
    model = BoundModel(messages=iter([AIMessage(content="ok")]))
    cfg = replace(settings, skills_dir=skills)
    with patch("app.agent.roles.tutor.build_chat_model", return_value=model):
        tutor_agent = module.TutorAgent(cfg=cfg)
    run_ctx = AgentRunContext(principal=principal, cfg=cfg)
    module.build_tutor_agent(model, replace(run_ctx, mcp_tools=tuple([fake_mcp])))
    expected_search = {"web_search"} if settings.search.api_key else set()
    assert tools_by_name["tutor"] == {*expected_search, "review"}
    assert tools_by_name["explorer"] == expected_search
    assert tools_by_name["worker"] == {"review", "fake_mcp"}
    delegation = next(m for m in stacks["tutor"] if m.name == "SubAgentMiddleware")
    task_tool = next(t for t in delegation.tools if t.name == "task")
    assert "一个边界明确的局部模块" in task_tool.description
    assert "不承接用户完整任务或全部功能" in task_tool.description
    assert fake_mcp.description not in task_tool.description
    assert all("MEMORY-ONLY-ON-DEMAND" not in prompt for prompt in prompts.values())
    assert "# 产物交付与停止条件" in prompts["tutor"] and "# 产物交付与停止条件" in prompts["worker"]
    for name in ("tutor", "explorer", "worker"):
        filesystem = next(m for m in stacks[name] if m.name == "WorkspaceFilesystemMiddleware")
        if name == "explorer":
            assert "# 文件修改与工具选择" not in prompts[name]
            assert "严格只读，不修改任何文件" in prompts[name]
            assert {item.name for item in filesystem.tools} == {"ls", "read_file", "glob", "grep"}
            assert filesystem._tool_token_limit_before_evict == settings.agent.context.tool_result_tokens
        else:
            assert prompts[name].count("# 文件修改与工具选择") == 1
            assert "使用系统工具" in prompts[name]
            execute = next(item for item in filesystem.tools if item.name == "execute")
            assert "Kokoro" not in execute.description
            assert "HyperFrames" not in execute.description
            assert {item.name for item in filesystem.tools} == {
                "ls", "read_file", "write_file", "edit_file", "delete",
                "glob", "grep", "execute",
            }
        names = [middleware.name for middleware in stacks[name]]
        expected = [
            "ModelCallLimitMiddleware",
            "ToolTraceMiddleware",
            "ToolMediaMiddleware",
            "ToolErrorMiddleware",
            "WorkspaceFilesystemMiddleware",
            "UnsupportedContentMiddleware",
            "ToolHistoryMiddleware",
            "WorkingSummarizationMiddleware",
            "ModelInputMiddleware",
            "ModelRetryMiddleware",
            "ModelTraceMiddleware",
            "ModelResponseMiddleware",
            "ModelRefusalMiddleware",
        ]
        if name in ("tutor", "worker"):
            expected = [*expected, "ShellGuardMiddleware", "FileMutationMiddleware"]
        if name == "worker":
            expected = ["SkillsMiddleware", *expected]
        if name == "tutor":
            expected = [
                "SubAgentMiddleware", "TodoListMiddleware", "SkillsMiddleware",
                *expected,
            ]
        assert names == expected

    first_stacks = stacks.copy()
    stacks.clear()
    run_ctx2 = AgentRunContext(principal=principal, cfg=cfg)
    module.build_tutor_agent(model, replace(run_ctx2, mcp_tools=tuple([])))
    delegation = next(m for m in stacks["tutor"] if m.name == "SubAgentMiddleware")
    assert "fake_mcp" not in delegation.tools[0].description
    assert "fake_mcp" not in tools_by_name["tutor"]
    assert tools_by_name["worker"] == {"review"}
    for name, middleware in stacks.items():
        assert len(middleware) == len(first_stacks[name])
        for previous, current in zip(first_stacks[name], middleware, strict=True):
            assert previous.name == current.name
            if current is not previous:
                assert current is not previous


@pytest.mark.parametrize("outcome", ["completed", "failed_before_chunk", "failed_after_chunk"])
async def test_real_stream_retry_uses_lifecycle_even_with_same_message_id(
    tmp_path: Path, db_session: AsyncSession, outcome: str
) -> None:
    """同 ID 重试只展示并保存本次正文，无新分片就失败时不能保存已撤回内容。"""
    from langchain_core.exceptions import ModelTimeoutError
    from langchain_core.outputs import ChatGenerationChunk

    from app.repositories import chat as repo
    from app.agent.roles.tutor import TutorAgent
    from app.services.runs import RunService

    class Retrying(BoundModel):
        """第一次流中断，第二次以相同 ID 成功或再次失败。"""

        disable_streaming: bool = False
        attempts: int = 0

        def _stream(
            self, messages: Any, stop: Any = None, run_manager: Any = None, **kwargs: Any
        ) -> Any:
            """产生可恢复中断，禁止通过消息 ID 判断重试。"""
            self.attempts += 1
            if self.attempts == 1:
                yield ChatGenerationChunk(
                    message=AIMessageChunk(content="应撤回旧正文", id="same-id")
                )
                raise ModelTimeoutError("模拟超时")
            if outcome == "failed_after_chunk":
                yield ChatGenerationChunk(message=AIMessageChunk(content="本次残片", id="same-id"))
            if outcome != "completed":
                raise ModelTimeoutError("重试失败")
            yield ChatGenerationChunk(message=AIMessageChunk(content="完整答案", id="same-id"))

    skills = tmp_path / "skills"
    skills.mkdir()
    principal = ChatPrincipal("u", "c", tmp_path / "ws", tmp_path / "mem")
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2, role='tutor')
    (principal.memory_dir / "AGENTS.md").write_text("学习者")
    model = Retrying(messages=iter([]))
    cfg = replace(
        settings, skills_dir=skills, agent=replace(settings.agent, execution=replace(settings.agent.execution, model_retries=1))
    )
    with patch("app.agent.roles.tutor.build_chat_model", return_value=model):
        agent = TutorAgent(cfg=cfg)
    events = []
    run_outcome: RunOutcome | None = None

    async def collect() -> None:
        """保留失败前的流事件，用于检查重试撤回是否只发生一次。"""
        nonlocal run_outcome
        async for item in agent.stream_run([HumanMessage(content='问题')], principal=principal):
            if isinstance(item, RunOutcome):
                run_outcome = item
            elif isinstance(item, StreamEvent):
                events.append((item.name, item.data))

    if outcome == "completed":
        await collect()
        assert run_outcome is not None and run_outcome.status == "completed"
        assert run_outcome.final_message is not None and run_outcome.final_message.content == "完整答案"
        assert run_outcome.partial_text == ""
    else:
        await collect()
        assert run_outcome is not None and run_outcome.status == "failed"
        assert isinstance(run_outcome.exception, ModelTimeoutError)
        assert "重试失败" in str(run_outcome.exception)
        assert run_outcome.partial_text == "" and run_outcome.final_message is None
        conv = await repo.create_conversation(db_session, "u")
        user = await repo.save_user_turn(db_session, conv, content=[{"type": "text", "text": "问题"}])
        await db_session.commit()
        await RunService(agent=agent).save_run_result(
            db_session,
            user_id="u",
            conversation_id=conv.id,
            user_message_id=user.id,
            regenerate=False,
            outcome=RunOutcome(status="failed", error="生成失败"),
        )
        rows = await repo.list_messages(db_session, conv.id)
        assert rows[-1].content == [{"type": "text", "text": "生成失败"}]
    assert model.attempts == 2
    resets = [
        data
        for kind, data in events
        if kind == "message" and data.get("reset") and data["text"] == ""
    ]
    assert len(resets) == (1 if outcome == "completed" else 2)
    assert all(kind != "model_response" for kind, _ in events)


@pytest.mark.parametrize("failure", ["invalid_tool", "empty_summary"])
async def test_invalid_model_results_never_become_success(tmp_path: Path, failure: str) -> None:
    """非法工具协议和空摘要明确失败，不产生完整回答或成功摘要进度。"""
    from app.agent.roles.tutor import build_tutor_agent
    from app.agent.runtime.model import ModelProtocolError
    from app.agent.runtime.stream import stream_graph

    skills = tmp_path / "skills"
    skills.mkdir()
    principal = ChatPrincipal("u", "c", tmp_path / "ws", tmp_path / "mem")
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2, role='tutor')
    (principal.memory_dir / "AGENTS.md").write_text("学习者")
    outcome: RunOutcome | None = None
    history = [HumanMessage(content="问题")]
    model = BoundModel(
        messages=iter(
            [
                AIMessage(
                    content="处理前文",
                    invalid_tool_calls=[
                        {"id": "bad", "name": "write_file", "args": "{broken", "error": "parse"}
                    ],
                )
            ]
        )
    )
    cfg = replace(settings, skills_dir=skills)
    if failure == "empty_summary":
        model = BoundModel(messages=iter([AIMessage(content="")]))
        history = [HumanMessage(content="旧历史" * 1000) for _ in range(8)] + history
        cfg = replace(
            cfg, agent=replace(
                cfg.agent,
                llm=replace(cfg.agent.llm, max_output_tokens=512),
                context=replace(cfg.agent.context, context_window=16000),
            )
        )
    run_ctx = AgentRunContext(principal=principal, cfg=cfg)
    graph = build_tutor_agent(model, run_ctx)
    events = []
    # 唯一终态契约：模型协议失败通过 RunOutcome(status="failed", exception=...) 返回，不再重复抛异常。
    async for item in stream_graph(graph, history, principal=principal, cfg=cfg):
        if isinstance(item, RunOutcome):
            outcome = item
        else:
            events.append(item)
    assert outcome is not None and outcome.status == "failed" and outcome.final_message is None
    assert isinstance(outcome.exception, ModelProtocolError)
    assert "无法解析" in str(outcome.exception) or "有效摘要" in str(outcome.exception)


@pytest.mark.parametrize("result_kind", ["message", "dict", "tuples"])
async def test_trace_shell_failure_keeps_original_head_and_tail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, result_kind: str,
) -> None:
    """非零退出码、原始输出首尾同时进入日志和 progress.result。"""
    from app.agent.harness.middleware import trace as module

    frames: list[dict[str, Any]] = []
    logs: list[str] = []
    monkeypatch.setattr(module, "get_stream_writer", lambda: frames.append)
    monkeypatch.setattr(module, "get_config", lambda: {"metadata": {}})
    skills = tmp_path / "skills"
    skills.mkdir()
    principal = ChatPrincipal("u", "c", tmp_path, tmp_path / "memory")
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2, role='tutor')
    trace = module.ToolTraceMiddleware("tutor", principal=principal)
    fs_middleware = WorkspaceFilesystemMiddleware(backend=backend, role='tutor', max_execute_timeout=10, tool_token_limit_before_evict=4096)
    fs_middleware._tool_token_limit_before_evict = None
    error_middleware = ToolErrorMiddleware(on_error=format_tool_error)

    def capture(action: str, detail: str = "", **kwargs: Any) -> None:
        """记录真实 Trace 生成的日志内容。"""
        logs.append(action + detail)

    trace._trace.log = capture  # type: ignore[method-assign]
    request = ToolCallRequest(
        tool_call={"name": "execute", "id": "failure", "args": {"command": "node test.cjs"}},
        tool=None,
        state={},
        runtime=None,
    )

    async def handler(request: ToolCallRequest) -> ToolMessage | Command:
        """返回带前缀长列表和末尾真实错误的失败结果。"""
        message = ToolMessage(
            content=f"START {tmp_path}/file password=secret\n"
            + "listing " * 500
            + "\nMODULE_NOT_FOUND",
            name="execute",
            tool_call_id="failure",
            artifact={"exit_code": 7},
        )
        if result_kind == "message":
            return message
        update = {"messages": [message]} if result_kind == "dict" else [("messages", [message])]
        return Command(update=update)

    traced = await trace.awrap_tool_call(
        request,
        partial(
            error_middleware.awrap_tool_call,
            handler=partial(fs_middleware.awrap_tool_call, handler=handler),
        ),
    )
    result = traced if isinstance(traced, ToolMessage) else dict(traced.update)["messages"][0]
    assert result.status == "success" and result.artifact == {"exit_code": 7}
    summary = frames[-1]["result"]
    assert frames[-1]["state"] == "failed"
    assert "exit_code=7" in summary and "START" in summary and "MODULE_NOT_FOUND" in summary
    assert str(tmp_path) in summary and "password=secret" in summary
    assert "exit_code=7" in logs[-1]
    assert "START" in logs[-1] and "MODULE_NOT_FOUND" in logs[-1]
    assert "password=secret" not in logs[-1]


def test_trace_compact_and_bounded() -> None:
    """单行摘要折叠换行、标注截断长度，Todo 与 Token 字段保持完整。"""
    from app.agent.harness.middleware.trace import compact, compact_tail, format_todos, model_result

    assert compact("第一行\n第二行") == "第一行 第二行"
    summary = compact("x" * 3000, 300)
    assert summary.startswith("x" * 300) and "+2700 字符" in summary
    tail = compact_tail("y" * 5000, 300)
    assert len(tail) <= 300 and tail.count(" … ") == 1
    assert tail.startswith("y" * 140) and tail.endswith("y" * 140)
    todos = [
        {"status": "pending", "content": "待办"},
        {"status": "in_progress", "content": "执行"},
        {"status": "completed", "content": "完成"},
    ]
    assert format_todos(todos).splitlines() == ["[待执行] 待办", "[进行中] 执行", "[已完成] 完成"]
    assert model_result(AIMessage(content="回答")) == "finish=未提供"


@pytest.mark.parametrize(
    ("elapsed_ms", "text"),
    [
        (0, "0 ms"),
        (7, "7 ms"),
        (999, "999 ms"),
        (1000, "1.0 s"),
        (1150, "1.1 s"),
        (1250, "1.3 s"),
        (5900, "5.9 s"),
    ],
)
def test_trace_duration_matches_frontend_rounding(elapsed_ms: int, text: str) -> None:
    """耗时的单位和中点舍入与前端 formatElapsed 的 toFixed(1) 一致。"""
    from app.agent.harness.middleware.trace import duration

    assert duration(elapsed_ms) == text


async def test_trace_error_keeps_model_context_and_protocol_ids(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """模型错误显示真实名称与超时配置，调用关联仍保留在 SSE 中。"""
    from langchain_openai import ChatOpenAI

    from app.agent.harness import metrics as metrics_mod
    from app.agent.harness.middleware import trace as module

    frames: list[dict[str, Any]] = []
    logs: list[str] = []
    monkeypatch.setattr(module, "get_stream_writer", lambda: frames.append)
    monkeypatch.setattr(metrics_mod, "get_stream_writer", lambda: frames.append)
    monkeypatch.setattr(module, "get_config", lambda: {"metadata": {}})
    monkeypatch.setattr(metrics_mod, "get_config", lambda: {"metadata": {}})
    principal = ChatPrincipal("u", "c", tmp_path, tmp_path / "mem")
    trace = module.ModelTraceMiddleware("tutor", principal=principal)

    def capture(action: str, detail: str = "", **kwargs: Any) -> None:
        """记录展示文本，不改变协议数据。"""
        logs.append(action + detail)

    async def fail(request: ModelRequest) -> ModelResponse:
        """模拟请求超时而不调用真实模型。"""
        raise TimeoutError("连接读取超过时限")

    trace._trace.log = capture  # type: ignore[method-assign]
    model = ChatOpenAI(model="test-model", api_key="unused", timeout=300)
    request = ModelRequest(model=model, messages=[], state={}, runtime=None)
    with pytest.raises(TimeoutError):
        prepare = ModelInputMiddleware("tutor", workspace_backend(principal.workspace_dir))
        await prepare.awrap_model_call(request, partial(trace.awrap_model_call, handler=fail))
    progress = [e for e in frames if e.get("type") == "progress"]
    assert "test-model" in logs[-1] and "300" in logs[-1]
    assert "连接读取超过时限" in logs[-1]
    assert progress[-1]["state"] == "failed"
    assert progress[-1]["call_id"] not in logs[-1]


@pytest.mark.parametrize("agent", ["tutor", "worker"])
@pytest.mark.parametrize(
    "name", ["read_file", "write_file", "edit_file", "execute", "write_todos", "custom_tool"]
)
async def test_tool_terminal_log_matches_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agent: str, name: str
) -> None:
    """开始日志展示脱敏实际参数，成功终态精简且不改变进度或执行数据。"""
    from app.agent.harness.middleware import trace as module

    frames: list[dict[str, Any]] = []
    logs: list[tuple[str, str, dict[str, Any]]] = []
    clock = [100.0]
    monkeypatch.setattr(module, "get_stream_writer", lambda: frames.append)
    monkeypatch.setattr(
        module, "get_config", lambda: {"metadata": {"lc_subagent_tool_call_id": "parent"}}
    )
    monkeypatch.setattr(module.time, "perf_counter", lambda: clock[0])
    trace = module.ToolTraceMiddleware(
        agent,
        principal=ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory"),
    )

    def capture(action: str, detail: str = "", **kwargs: Any) -> None:
        """保留结束日志的字段，独立于终端版式进行核对。"""
        logs.append((action, detail, kwargs))

    trace._trace.log = capture  # type: ignore[method-assign]
    if name == "write_todos":
        args = {"todos": [{"status": "pending", "content": "完整任务" + "字" * 350}]}
    elif name == "custom_tool":
        args = {}
    else:
        args = {
            "command" if name == "execute" else "file_path": str(tmp_path / "work" / "中文.json"),
            "content": '第一行 {"中文": 1}\n' + "\n".join(f"第 {n} 行" for n in range(100)),
            "nested": {"api-key": "private", "path": str(tmp_path / "custom-skills" / "SKILL.md")},
        }
    original_args = deepcopy(args)
    request = ToolCallRequest(
        tool_call={"name": name, "id": "call-hidden", "args": args},
        tool=None,
        state={},
        runtime=None,
    )
    message = ToolMessage(
        content='结果 {"中文": true}\n' + "输出\n" * 50,
        tool_call_id="call-hidden",
        name=name,
        artifact={"exit_code": 0, "keep": True},
    )

    async def handler(request: ToolCallRequest) -> ToolMessage | Command:
        """模拟工具耗时及 Command 返回，不调用模型或真实业务存储。"""
        assert request.tool_call["args"] == original_args
        clock[0] = 101.25
        if name == "write_todos":
            return Command(update={"messages": [message], "todos": args["todos"]})
        return message

    returned = await trace.awrap_tool_call(request, handler)
    assert request.tool_call["args"] == original_args
    assert returned is message or isinstance(returned, Command)
    start, end = frames
    start_action, start_detail, _ = logs[0]
    action, detail, fields = logs[-1]
    assert start_action == "开始"
    assert (
        end["elapsed_ms"] == 1250
        and action == f"完成 {module.duration(end['elapsed_ms'])}"
    )
    assert fields["name"] == name and fields["phase"] == "tool"
    assert detail == end["result"]
    logged_args = start["args"]
    if name == "write_todos":
        assert start["args"]["todos"] == args["todos"]
        assert end["result"].startswith("任务计划已更新，共 1 项")
        assert logged_args["todos"][0]["content"].startswith("完整任务")
        assert logged_args["todos"] == args["todos"]
    elif name == "custom_tool":
        assert logged_args == {}
    else:
        assert start_detail.startswith("args=")
        assert '"api-key": "private"' not in start_detail
        assert start["args"]["content"].endswith("…") and len(start["args"]["content"]) == 301
        skills_path = str(tmp_path / "custom-skills" / "SKILL.md")
        assert start["args"]["nested"] == {"api-key": "[redacted]", "path": skills_path}
        assert logged_args["nested"]["api-key"] == "[redacted]"
        assert logged_args["content"].startswith('第一行 {"中文": 1}\n')
        assert "characters" not in start_detail and "bytes" not in start_detail
    assert "call-hidden" not in start_detail and "call-hidden" not in detail
    assert end["call_id"] == "call-hidden" and end["parent_call_id"] == "parent"
    assert (returned if isinstance(returned, ToolMessage) else dict(returned.update)["messages"][0]).artifact == message.artifact
    assert end["elapsed_ms"] >= 0


@pytest.mark.parametrize("content", ["", "<no output>"])
async def test_shell_no_output_has_explicit_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: str
) -> None:
    """无命令输出仍有精简成功终态，进度回执明确说明无输出。"""
    from app.agent.harness.middleware import trace as module

    frames: list[dict[str, Any]] = []
    logs: list[str] = []
    monkeypatch.setattr(module, "get_stream_writer", lambda: frames.append)
    monkeypatch.setattr(module, "get_config", lambda: {"metadata": {}})
    trace = module.ToolTraceMiddleware(
        "tutor",
        principal=ChatPrincipal("u", "c", tmp_path, tmp_path / "memory"),
    )

    def capture(action: str, detail: str = "", **kwargs: Any) -> None:
        """收集结束日志。"""
        logs.append(action + detail)

    async def handler(request: ToolCallRequest) -> ToolMessage:
        """返回原始空输出消息。"""
        return ToolMessage(content=content, tool_call_id="empty", name="execute")

    trace._trace.log = capture  # type: ignore[method-assign]
    traced = await trace.awrap_tool_call(
        ToolCallRequest(
            tool_call={"name": "execute", "id": "empty", "args": {"command": "true"}},
            tool=None,
            state={},
            runtime=None,
        ),
        handler,
    )
    assert frames[-1]["result"] == "无输出" and "完成" in logs[-1]
    assert "无输出" in logs[-1]
    assert "output_chars=" not in logs[-1]
    assert traced.content == content


@pytest.mark.parametrize(
    "outcome", ["completed", "failed", "sudo_required", "download_failed", "timeout", "cancelled"]
)
async def test_actual_bash_trace_has_one_complete_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    """假安装的成功、权限要求、下载失败、超时和取消均有唯一真实原因及结束日志。"""
    from app.agent.harness.middleware import trace as module

    frames: list[dict[str, Any]] = []
    logs: list[str] = []
    monkeypatch.setattr(module, "get_stream_writer", lambda: frames.append)
    monkeypatch.setattr(module, "get_config", lambda: {"metadata": {}})
    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    skills = tmp_path / "skills"
    skills.mkdir()
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2, role='tutor')
    trace = module.ToolTraceMiddleware("worker", principal=principal)
    fs_middleware = WorkspaceFilesystemMiddleware(backend=backend, role='tutor', max_execute_timeout=10, tool_token_limit_before_evict=4096)
    error_middleware = ToolErrorMiddleware(on_error=format_tool_error)
    script = "printf '开始\\n'; " + (
        "exec sleep 1.2"
        if outcome in {"timeout", "cancelled"}
        else "printf '完成\\n'"
        if outcome == "completed"
        else "printf '真实错误\\n' >&2; exit 7"
    )
    if outcome == "sudo_required":
        script = "printf '需要 sudo/root 权限或管理员密码\\n' >&2; exit 13"
    elif outcome == "download_failed":
        script = "printf '下载失败：连接被拒绝\\n' >&2; exit 22"
    # 只运行临时脚本模拟安装器输出，绝不调用真实 sudo、下载地址或软件安装器。
    (principal.workspace_dir / ".tmp").mkdir()
    (principal.workspace_dir / ".tmp/install.sh").write_text(script, encoding="utf-8")
    command = '/bin/bash .tmp/install.sh'
    request = ToolCallRequest(
        tool_call={"name": "execute", "id": "bash-call", "args": {"command": command}},
        tool=None,
        state={},
        runtime=None,
    )

    def capture(action: str, detail: str = "", **kwargs: Any) -> None:
        """收集真实 Shell 链路中生成的日志。"""
        logs.append(action + "\n" + detail)

    async def handler(request: ToolCallRequest) -> ToolMessage:
        """返回真实 Shell 结果，交给工作区中间件统一校正状态。"""
        response = await backend.aexecute(
            request.tool_call["args"]["command"], timeout=1 if outcome == "timeout" else 2
        )
        return ToolMessage(
            content=response.output,
            artifact={"exit_code": response.exit_code},
            name="execute",
            tool_call_id="bash-call",
        )

    trace._trace.log = capture  # type: ignore[method-assign]
    checked_handler = partial(
        error_middleware.awrap_tool_call,
        handler=partial(fs_middleware.awrap_tool_call, handler=handler),
    )
    if outcome == "cancelled":
        task = asyncio.create_task(trace.awrap_tool_call(request, checked_handler))
        await asyncio.sleep(0.03)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        await trace.awrap_tool_call(request, checked_handler)
    terminals = [event for event in frames if event["state"] != "running"]
    assert len(terminals) == 1 and len(logs) == 2
    end = terminals[0]
    assert end["state"] == {
        "timeout": "failed",
        "sudo_required": "failed",
        "download_failed": "failed",
    }.get(outcome, outcome)
    assert json.loads(logs[0].split("args=", 1)[1])["command"] == command
    assert module.duration(end["elapsed_ms"]).replace(" ", "") in logs[-1]
    if outcome == "cancelled":
        assert "取消信号" in logs[-1]
    elif end["state"] == "failed":
        assert "exit_code=" in logs[-1]
        assert "exit_code=" in logs[-1] or "TimeoutError" in logs[-1]
    else:
        assert "完成，耗时" in logs[-1] and "结果：" in logs[-1] and "output_chars=" not in logs[-1]
    if outcome == "timeout":
        assert "timed out" in end["result"] and "exit_code=124" in end["result"]
    elif outcome == "cancelled":
        assert "取消信号" in end["result"]
        await asyncio.sleep(1.3)
    elif outcome == "failed":
        assert "exit_code=7" in end["result"] and "真实错误" in end["result"]
    elif outcome == "sudo_required":
        assert "exit_code=13" in end["result"] and "sudo/root" in end["result"]
    elif outcome == "download_failed":
        assert "exit_code=22" in end["result"] and "连接被拒绝" in end["result"]
        assert "sudo" not in end["result"] and "权限" not in end["result"]
    else:
        assert "开始" in end["result"] and "完成" in end["result"]


def _write_png(root: Path) -> list[dict[str, str]]:
    """写入测试图片并返回附件引用。"""
    data = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
    (root / "a.png").write_bytes(data)
    return [{"attachment_id": "a", "filename": "a.png", "kind": "image",
             "stored": "a.png", "mime": "image/png", "sha256": hashlib.sha256(data).hexdigest()}]


def _has_image(message: Any) -> bool:
    """判断消息是否仍携带图片块。"""
    return isinstance(message.content, list) and any(
        isinstance(block, dict) and block.get("type") in {"image", "image_url"}
        for block in message.content
    )


async def test_text_model_never_receives_attachment_images(tmp_path: Path) -> None:
    """文本模型只得到图片路径与工具提示，原始历史引用保持不变。"""
    root = tmp_path / "ws"
    root.mkdir()
    ref = _write_png(root)[0]
    image = {"type": "image", "url": "/a.png", "mime_type": "image/png", "extras": ref}
    messages = [HumanMessage(content=[{"type": "text", "text": "问题"}, image])]
    from langchain.agents.middleware.types import ModelRequest, ModelResponse
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from app.agent.harness.middleware.model_input import ContextInputMiddleware

    model = GenericFakeChatModel(messages=iter([]))
    filtered = ContextInputMiddleware(allow_images=False, source_id="test")
    captured = []

    async def capture(prepared: ModelRequest) -> ModelResponse:
        """捕获能力过滤后的实际文本请求。"""
        captured.extend(await encode_model_messages(prepared.messages, workspace_backend(root)))
        return ModelResponse(result=[])

    await filtered.awrap_model_call(ModelRequest(model=model, messages=messages, state={}), capture)
    assert not any(_has_image(message) for message in captured)
    assert "/a.png" in captured[0].content[-1]["text"]
    assert _has_image(messages[0])
    assert messages[0].content[-1]["extras"] == ref


async def test_vision_model_expands_current_turn_without_mutating_history(tmp_path: Path) -> None:
    """恢复时将旧图转为引用，发送时只临时编码本轮原图。"""
    root = tmp_path / "ws"
    root.mkdir()
    ref = _write_png(root)[0]
    image = {"type": "image", "url": "/a.png", "mime_type": "image/png", "extras": ref}
    old = HumanMessage(content=[{"type": "text", "text": "旧问题"}, image])
    messages = [*snapshot_messages([old, AIMessage(content="旧回答")]),
                HumanMessage(content=[{"type": "text", "text": "新问题"}, image])]
    prepared = await encode_model_messages(messages, workspace_backend(root))
    assert not _has_image(prepared[0])
    img_blocks = [b for b in prepared[2].content if isinstance(b, dict) and b.get("type") == "image"]
    assert _has_image(prepared[2]) and img_blocks and img_blocks[0]["base64"]
    assert any(
        isinstance(b, dict) and b.get("type") == "text" and ref["attachment_id"] in b.get("text", "")
        for b in prepared[2].content
    )
    assert messages[2].content[1] == image
    assert _has_image(old)


def test_preview_args_and_trace_redact_inline_base64() -> None:
    """内联 Base64 数据不进入工具参数日志或历史参数摘要。"""
    from app.agent.harness.context.messages import compact_tool_args
    from app.agent.harness.middleware.trace import compact

    data = "data:image/png;base64," + "A" * 600
    assert "AAAA" not in compact_tool_args({"image_url": data}, text_limit=300)["image_url"]
    assert "AAAA" not in compact({"image_url": data})


async def test_tutor_mcp_tools_allowlist_and_worker_default(tmp_path: Path) -> None:
    """MCP 工具默认仅授予 Worker；配置 tutor_mcp_tools 后 Tutor 按白名单开放。"""
    from app.agent.roles.tutor import build_tutor_agent
    from app.agent.roles.worker import build_worker_agent

    @tool
    def keep_tool() -> str:
        """允许授予 Tutor 的工具。"""
        return "keep"

    @tool
    def drop_tool() -> str:
        """默认仅由 Worker 执行的工具。"""
        return "drop"

    skills = tmp_path / "skills"
    skills.mkdir()
    principal = ChatPrincipal("u", "c", tmp_path / "ws", tmp_path / "mem")
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2, role='tutor')
    model = BoundModel(messages=iter([AIMessage(content="ok")]))
    worker_spec = build_worker_agent(model, replace(AgentRunContext(principal=principal, cfg=replace(settings, skills_dir=skills)), mcp_tools=tuple([keep_tool, drop_tool])))
    assert {item.name for item in worker_spec["tools"]} >= {"keep_tool", "drop_tool"}

    default_graph = build_tutor_agent(model, replace(AgentRunContext(principal=principal, cfg=replace(settings, skills_dir=skills)), mcp_tools=tuple([keep_tool, drop_tool])))
    default_tutor_tools = set(default_graph.nodes["tools"].bound.tools_by_name)
    assert "keep_tool" not in default_tutor_tools and "drop_tool" not in default_tutor_tools

    allowed_graph = build_tutor_agent(model, replace(AgentRunContext(principal=principal, cfg=replace(settings, skills_dir=skills, agent=replace(settings.agent, tutor_mcp_tools=('keep_tool',)))), mcp_tools=tuple([keep_tool, drop_tool])))
    allowed_tutor_tools = set(allowed_graph.nodes["tools"].bound.tools_by_name)
    assert "keep_tool" in allowed_tutor_tools and "drop_tool" not in allowed_tutor_tools


async def test_unknown_task_error_propagates_without_losing_sibling_result() -> None:
    """非模型异常保持原样传播；并发兄弟任务的成功结果仍保留。"""
    middleware = ToolErrorMiddleware(on_error=format_tool_error)

    def make_request(call_id: str) -> ToolCallRequest:
        """构造只带任务工具标识的最小请求。"""
        return ToolCallRequest(
            tool_call={"name": "task", "id": call_id, "args": {}},
            tool=None, state={}, runtime=None,
        )

    async def succeed(call_request: ToolCallRequest) -> ToolMessage:
        """返回成功的任务结果。"""
        return ToolMessage(content="完成", tool_call_id=call_request.tool_call["id"])

    async def crash(_call_request: ToolCallRequest) -> ToolMessage:
        """模拟非模型异常，不能被转换成成功或可恢复结果。"""
        raise ValueError("internal bug")

    results = await asyncio.gather(
        middleware.awrap_tool_call(make_request("ok"), succeed),
        middleware.awrap_tool_call(make_request("bad"), crash),
        return_exceptions=True,
    )
    assert isinstance(results[0], ToolMessage) and results[0].content == "完成"
    assert isinstance(results[1], ValueError)


async def test_parallel_file_mutation_conflict_is_fully_traced(tmp_path: Path) -> None:
    """同轮并发修改同一文件被预检拒绝时，ToolTraceMiddleware 完整记录终态与配对回执。"""
    from app.agent.roles.tutor import TutorAgent

    skills = tmp_path / "skills"
    skills.mkdir()
    principal = ChatPrincipal("u", "c", tmp_path / "ws", tmp_path / "mem")
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2, role='tutor')
    (principal.memory_dir / "AGENTS.md").write_text("学习者")
    model = BoundModel(
        messages=iter([
            AIMessage(
                content="",
                tool_calls=[
                    {"id": "dup-1", "name": "write_file", "args": {"file_path": "dup.txt", "content": "A"}},
                    {"id": "dup-2", "name": "write_file", "args": {"file_path": "dup.txt", "content": "B"}},
                ],
            ),
            AIMessage(content="已避开同文件并发修改"),
        ])
    )
    outcome: RunOutcome | None = None
    with patch("app.agent.roles.tutor.build_chat_model", return_value=model):
        agent = TutorAgent(cfg=replace(settings, skills_dir=skills))
    events = []
    async for item in agent.stream_run([HumanMessage(content='写入文件')], principal=principal):
        if isinstance(item, RunOutcome):
            outcome = item
        elif isinstance(item, StreamEvent):
            events.append((item.name, item.data))

    assert not (principal.workspace_dir / "dup.txt").exists()
    failed = {
        data["call_id"]: data
        for kind, data in events
        if kind == "progress" and data.get("phase") == "tool" and data.get("state") == "failed"
    }
    assert set(failed) == {"dup-1", "dup-2"}
    traced_tools = {
        msg.tool_call_id: msg
        for msg in outcome.snapshot.messages
        if isinstance(msg, ToolMessage) and msg.tool_call_id in {"dup-1", "dup-2"}
    }
    assert set(traced_tools) == {"dup-1", "dup-2"}
    assert all(msg.status == "error" for msg in traced_tools.values())


async def test_multimodal_image_retained_during_intermediate_tool_calls(tmp_path: Path) -> None:
    """模型输出过渡文本加 tool_calls 后仍保图，直到无 tool_calls 最终回答才裁剪旧图。"""
    workspace = tmp_path / "ws"
    img_dir = workspace / "attachments"
    img_dir.mkdir(parents=True)
    raw = b"\x89PNG\r\n\x1a\nfake"
    (img_dir / "chart.png").write_bytes(raw)
    sha = hashlib.sha256(raw).hexdigest()
    ref = {"attachment_id": "chart", "filename": "chart.png", "kind": "image",
           "stored": "attachments/chart.png", "mime": "image/png", "sha256": sha}
    image_message = HumanMessage(content=[{"type": "text", "text": "看图"},
        {"type": "image", "url": "/attachments/chart.png", "mime_type": "image/png", "extras": ref}])

    during_tools = ModelRequest(
        model=BoundModel(messages=iter([])),
        messages=[
            image_message,
            AIMessage(
                content="我先查下目录再给你回答",
                tool_calls=[{"id": "c1", "name": "ls", "args": {"path": "."}}],
            ),
            ToolMessage(content="[]", name="ls", tool_call_id="c1"),
        ],
        state={},
        runtime=None,
    )
    first = await encode_model_messages(during_tools.messages, workspace_backend(workspace))
    first_blocks = first[0].content
    assert isinstance(first_blocks, list) and any(
        isinstance(b, dict) and b.get("type") == "image" for b in first_blocks
    )

    after_answer = ModelRequest(
        model=BoundModel(messages=iter([])),
        messages=[
            image_message,
            AIMessage(content="图中显示峰值出现在第 3 步。"),
            HumanMessage(content="继续追问"),
        ],
        state={},
        runtime=None,
    )
    second = await encode_model_messages(snapshot_messages(after_answer.messages), workspace_backend(workspace))
    second_blocks = second[0].content
    assert not any(
        isinstance(b, dict) and b.get("type") == "image" for b in second_blocks
    )


@pytest.mark.parametrize("main_thinking", [False, True])
async def test_summary_thinking_is_always_disabled(
    tmp_path: Path, main_thinking: bool,
) -> None:
    """摘要固定关闭思考，独立于主对话且不修改传入模型。"""
    from app.agent.harness.middleware.summary import build_summary_middleware
    from app.agent.runtime.model import configure_model_thinking

    skills = tmp_path / "skills"
    skills.mkdir()
    principal = ChatPrincipal("u", "c", tmp_path / "ws", tmp_path / "mem")
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2, role='tutor')
    cfg = replace(
        settings,
        skills_dir=skills,
        agent=replace(
            settings.agent,
            llm=replace(
                settings.agent.llm,
                provider="deepseek",
                model="deepseek-chat",
                base_url="http://127.0.0.1:9999/v1",
                api_key="test-key",
            ),
        ),
    )
    thinking_model = ReasoningChatOpenAI(
        model="deepseek-chat",
        api_key="test-key",
        base_url="http://127.0.0.1:9999/v1",
        model_source=cfg.agent.llm.source_id,
    )
    thinking_model = configure_model_thinking(thinking_model, cfg, enable_thinking=main_thinking)
    main_body = {"thinking": {"type": "enabled" if main_thinking else "disabled"}}
    assert thinking_model.extra_body == main_body

    summary_middleware = build_summary_middleware(
        thinking_model,
        name="tutor",
        backend=backend,
        cfg=cfg,
    )
    captured_models: list[Any] = []

    from app.agent.harness.middleware import summary as summary_mod

    orig_cls = summary_mod.BudgetedSummary

    class ProbeSummary(orig_cls):
        """记录实例化摘要中间件时传入的实际模型配置。"""

        def __init__(self, *, model: Any, **kwargs: Any) -> None:
            captured_models.append(model)
            super().__init__(model=model, **kwargs)

        async def awrap_model_call(self, request: Any, handler: Any) -> Any:
            return await handler(request)

    summary_mod.BudgetedSummary = ProbeSummary  # type: ignore[misc]
    try:
        async def noop(_req: ModelRequest) -> ModelResponse:
            return ModelResponse(result=[AIMessage(content="ok")])

        await summary_middleware.awrap_model_call(
            ModelRequest(model=thinking_model, messages=[], state={}, runtime=None),
            noop,
        )
    finally:
        summary_mod.BudgetedSummary = orig_cls  # type: ignore[misc]

    assert len(captured_models) == 1
    assert captured_models[0].extra_body == {
        "thinking": {"type": "disabled"},
    }
    assert thinking_model.extra_body == main_body


async def test_tutor_fixed_overhead_eviction_and_append_tail_preview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tutor 真实完整提示词与工具开销受控、不输出恒等路径映射、三角色启用 4096 驱逐、追加冲突带尾部预览。"""
    from deepagents.middleware import subagents

    from app.agent.roles import tutor as module

    captured_reqs: list[ModelRequest] = []
    orig_create = module.create_agent
    stacks: dict[str, list[AgentMiddleware]] = {}

    class InspectSystem(AgentMiddleware):
        """捕获进入真实模型的完整系统提示词与工具列表。"""

        async def awrap_model_call(
            self, request: ModelRequest, handler: Any
        ) -> ModelResponse:
            """记录本次模型调用参数并透传执行。"""
            captured_reqs.append(request)
            return await handler(request)

    def capture(*args: Any, **kwargs: Any) -> Any:
        """收集真实中间件栈，并在 Tutor 内层无侵入观测最终请求。"""
        stacks[kwargs["name"]] = list(kwargs["middleware"])
        if kwargs["name"] == "tutor":
            kwargs["middleware"] = [*kwargs["middleware"], InspectSystem()]
        return orig_create(*args, **kwargs)

    monkeypatch.setattr(module, "create_agent", capture)
    monkeypatch.setattr(subagents, "create_agent", capture)
    skills = tmp_path / "skills"
    skills.mkdir()
    principal = ChatPrincipal("u", "c", tmp_path / "ws", tmp_path / "mem")
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2, role='tutor')
    (principal.memory_dir / "AGENTS.md").write_text("学习者")
    cfg = replace(settings, skills_dir=skills)
    probe_model = BoundModel(messages=iter([AIMessage(content="ok")]))
    with patch("app.agent.roles.tutor.build_chat_model", return_value=probe_model):
        tutor_agent = module.TutorAgent(cfg=cfg)
    graph = module.build_tutor_agent(probe_model, AgentRunContext(principal=principal, cfg=cfg))
    await graph.ainvoke({"messages": [HumanMessage(content="hi")]}, context=principal)

    assert "## Shell paths vs. virtual paths" in str(captured_reqs[0].system_message.content)
    fixed = count_context_tokens(
        [],
        system_message=captured_reqs[0].system_message,
        tools=captured_reqs[0].tools,
    )
    assert fixed <= settings.agent.input_budget
    for name in ("tutor", "explorer", "worker"):
        role_fs = next(m for m in stacks[name] if m.name == "WorkspaceFilesystemMiddleware")
        assert role_fs._tool_token_limit_before_evict == 4096

    await backend.awrite("log.txt", "L1\nL2\n")
    changed = await backend.aedit("/log.txt", "L2", "L3")
    assert changed.error is None and changed.occurrences == 1


async def test_read_file_pagination_footer_reports_lines_bytes_and_next_offset(
    tmp_path: Path,
) -> None:
    """分页读取与 4096 Token 大小截断均返回总行数、总字节数与下一页 offset，完整读取不附加尾注。"""
    import re

    skills = tmp_path / "skills"
    skills.mkdir()
    principal = ChatPrincipal("u", "c", tmp_path / "ws", tmp_path / "mem")
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2, role='tutor')
    fs = WorkspaceFilesystemMiddleware(backend=backend, tool_token_limit_before_evict=4096, role='tutor', max_execute_timeout=10)

    small_body = "\n".join(f"row-{i}" for i in range(1, 21)) + "\n"
    large_body = "\n".join(f"line-{i}: " + "x" * 80 for i in range(1, 501)) + "\n"
    await backend.awrite("small.txt", small_body)
    await backend.awrite("large.txt", large_body)
    small_bytes = len(small_body.encode("utf-8"))
    large_bytes = len(large_body.encode("utf-8"))

    read_tool = next(t for t in fs.tools if t.name == "read_file")

    class DummyRuntime:
        """提供最小 tool_call_id 供 read_file 构造 ToolMessage。"""

        def __init__(self, call_id: str) -> None:
            """保存工具调用 ID。"""
            self.tool_call_id = call_id

    async def invoke_read(call_id: str, file_path: str, *, offset: int = 0, limit: int = 2000) -> ToolMessage:
        """经 WorkspaceFilesystemMiddleware.awrap_tool_call 调用真实 read_file 工具。"""
        args = {"file_path": file_path, "offset": offset, "limit": limit}
        request = ToolCallRequest(
            tool_call={"id": call_id, "name": "read_file", "args": args},
            tool=read_tool,
            state={},
            runtime=DummyRuntime(call_id),  # type: ignore[arg-type]
        )

        async def call_tool(req: ToolCallRequest) -> ToolMessage | Command:
            """执行底层异步 read_file 包装函数。"""
            assert req.tool is not None
            return await req.tool.coroutine(
                **req.tool_call["args"], runtime=req.runtime
            )

        res = await fs.awrap_tool_call(request, call_tool)
        assert isinstance(res, ToolMessage)
        return res

    partial = await invoke_read("r1", "small.txt", offset=0, limit=5)
    assert "@@ lines 1-5 of 20 | next offset 5 @@" in partial.content

    full = await invoke_read("r2", "small.txt", offset=0, limit=50)
    assert "[已截断：" not in full.content

    truncated = await invoke_read("r3", "large.txt", offset=0, limit=500)
    assert "truncated" in truncated.content and len(truncated.content) < len(large_body)
    assert "line-1:" in truncated.content


async def test_model_trace_captures_first_output_without_child_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ModelTraceMiddleware 直接通过 ContextVar 挂载首包回调，不新建子 Task 且不泄漏配置。"""
    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
    from langchain_core.runnables.config import (
        get_async_callback_manager_for_config,
        var_child_runnable_config,
    )

    from app.agent.harness import metrics as metrics_module
    from app.agent.harness.middleware import trace as trace_module
    from app.agent.harness.middleware.trace import FirstOutputCallback, ModelTraceMiddleware

    model_logs: list[str] = []

    class StreamingProbeModel(BaseChatModel):
        """触发异步流分片回调的测试模型。"""

        @property
        def _llm_type(self) -> str:
            """返回测试模型类型名。"""
            return "streaming-probe"

        def _generate(self, messages: Any, stop: Any = None, run_manager: Any = None, **kwargs: Any) -> ChatResult:
            """提供同步兜底生成以满足抽象基类契约。"""
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="ok"))])

        async def _astream(self, messages: Any, stop: Any = None, run_manager: Any = None, **kwargs: Any) -> Any:
            """发送带短延迟的流式分片以触发首包计时。"""
            await asyncio.sleep(0.01)
            chunk = ChatGenerationChunk(message=AIMessageChunk(content="hello"))
            if run_manager is not None:
                await run_manager.on_llm_new_token("hello", chunk=chunk)
            yield chunk

        def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
            """原样返回自身以支持 create_agent 绑定工具。"""
            return self

    def capture_log(_self: Any, _action: str, detail: str = "", **kwargs: Any) -> None:
        """收集模型阶段完成日志内容，核对首包耗时。"""
        if kwargs.get("phase") == "model" and "首包=" in detail:
            model_logs.append(detail)

    monkeypatch.setattr(trace_module._TraceEmitter, "log", capture_log)
    principal = ChatPrincipal("u", "c", tmp_path / "ws", tmp_path / "mem")
    mw = ModelTraceMiddleware("tutor", principal=principal)
    graph = create_agent(model=StreamingProbeModel(), tools=[], middleware=[mw])
    async for _ in graph.astream({"messages": [HumanMessage(content="hi")]}, stream_mode=["messages", "values"]):
        pass

    assert len(model_logs) == 1 and "首包=未提供" not in model_logs[0]

    # 直接验证 awrap_model_call 在同一 Task 内执行 handler，且完成后重置 ContextVar。
    outer_task = asyncio.current_task()
    handler_tasks: list[asyncio.Task[Any] | None] = []
    monkeypatch.setattr(trace_module, "get_stream_writer", lambda: (lambda _event: None))
    monkeypatch.setattr(metrics_mod, "get_stream_writer", lambda: (lambda _event: None))
    token = var_child_runnable_config.set({"metadata": {}})
    try:
        async def probe_handler(_req: ModelRequest) -> ModelResponse:
            """记录内层 handler 执行所在 Task。"""
            handler_tasks.append(asyncio.current_task())
            return ModelResponse(result=[AIMessage(content="ok")])

        await mw.awrap_model_call(
            ModelRequest(model=BoundModel(messages=iter([])), messages=[], state={}, runtime=None),
            probe_handler,
        )
        cfg = var_child_runnable_config.get()
        assert cfg is not None
        handlers = get_async_callback_manager_for_config(cfg).handlers
        assert not any(isinstance(h, FirstOutputCallback) for h in handlers)
    finally:
        var_child_runnable_config.reset(token)

    assert handler_tasks == [outer_task]


async def test_tool_history_edit_clears_batch_to_protect_kv_cache() -> None:
    """KV Cache 保护：配置 clear_at_least 后一次释放足够预算并在达标后提前停止清理。"""
    from app.agent.harness.middleware.context import ToolHistoryMiddleware

    edit = ToolHistoryMiddleware(trigger=500, clear_at_least=2048, keep=1)
    messages: list[Any] = []
    for i in range(5):
        messages.append(
            AIMessage(
                content="",
                tool_calls=[{
                    "id": f"call-{i}",
                    "name": "read_file",
                    "args": {"file_path": f"file{i}.txt"},
                    "type": "tool_call",
                }],
            )
        )
        messages.append(
            ToolMessage(content="token_chunk " * 400, name="read_file", tool_call_id=f"call-{i}")
        )

    async def capture(request: ModelRequest) -> ModelResponse:
        """捕获实际中间件交给下游的消息。"""
        messages[:] = request.messages
        return ModelResponse(result=[])

    await edit.awrap_model_call(
        ModelRequest(model=BoundModel(messages=iter([])), messages=messages, tools=[], state={"messages": messages}),
        capture,
    )
    cleared_flags = [
        isinstance(m, ToolMessage) and m.content == "[cleared]"
        for m in messages
    ]
    # 前两三条被清理达到 >=2048 tokens 后立即停止，第 4 条未动、最后 1 条（keep=1）未动。
    assert any(cleared_flags) and cleared_flags.count(True) < 4


async def test_chat_service_events_wakes_immediately_on_notify(
    db_session: AsyncSession, temp_roots: tuple[Path, Path],
) -> None:
    """SSE 推送信号唤醒：写入事件并触发 _notify_run 后 80ms 内即可收到，无需等 200ms 轮询。"""
    import time

    from types import SimpleNamespace

    from app.repositories import chat as repo
    from app.services.runs import RunService
    from app.models import AgentRun, RunEvent

    ws, mem = temp_roots
    service = RunService(agent=SimpleNamespace(cfg=replace(settings, chat_workspace_dir=ws, memory_dir=mem)))
    conv = await repo.create_conversation(db_session, "u", "SSE 唤醒")
    run = AgentRun(id="run-fast-sse", conversation_id=conv.id, user_id="u", active_key=conv.id, status="running")
    db_session.add(run)
    await db_session.commit()

    received: list[tuple[int, str, dict[str, Any]]] = []

    async def consume() -> None:
        """监听事件流，收到第二条后结束。"""
        async for item in service.events(run, 0):
            received.append(item)
            if item[1] == "end":
                break

    consumer = asyncio.create_task(consume())
    await asyncio.sleep(0.02)
    started = time.perf_counter()
    await service.finish_run("run-fast-sse", "completed", events=[
        RunEvent(run_id="run-fast-sse", name="done", data={"message_id": 1})
    ])
    await asyncio.wait_for(consumer, timeout=0.1)
    elapsed_ms = (time.perf_counter() - started) * 1000
    assert [name for _, name, _ in received] == ["done", "end"]
    assert elapsed_ms < 80


async def test_search_failure_preserves_cause_and_error_status(monkeypatch: pytest.MonkeyPatch) -> None:
    """搜索 SDK 的错误载荷变成带原始原因的失败回执，不再伪装成无结果。"""
    from app.agent.tools import search
    from langchain_core.tools import ToolException

    cause = ConnectionRefusedError("test search endpoint unavailable")

    class FailedSearch:
        """替代网络搜索 SDK，按当前依赖契约返回错误载荷。"""

        def __init__(self, **kwargs: Any) -> None:
            """确认内部工具不会先把异常转换成成功字符串。"""
            assert kwargs["handle_tool_error"] is False

        async def ainvoke(self, payload: dict[str, str]) -> dict[str, Any]:
            """返回 SDK 的实际错误结构。"""
            return {"error": cause}

    monkeypatch.setattr(search, "TavilySearch", FailedSearch)
    monkeypatch.setattr(search, "settings", replace(
        settings, search=replace(settings.search, api_key="test"),
    ))
    with pytest.raises(ToolException) as raised:
        await search.web_search.ainvoke({"query": "test query"})
    assert raised.value.__cause__ is cause
    request = ToolCallRequest(tool_call={"name": "web_search", "id": "search-failure", "args": {}},
                              tool=None, state={}, runtime=None)

    async def execute(request: ToolCallRequest) -> ToolMessage:
        """将搜索错误交给现有官方工具边界。"""
        raise raised.value

    result = await ToolErrorMiddleware(on_error=format_tool_error).awrap_tool_call(request, execute)
    assert result.status == "error" and "联网搜索服务调用失败" in result.content
