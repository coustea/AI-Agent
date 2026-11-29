"""有效上下文、工具结果、调用观测与生产装配的隔离回归测试。"""

from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from langchain.agents import create_agent
from langchain.agents.middleware import AgentMiddleware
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

from app.chat.middleware.tokens import (
    ContextTokenMiddleware,
    count_context_tokens,
    estimate_context,
)
from app.chat.middleware.tool_guard import guard_tool_call
from app.chat.middleware.tool_result import ToolResultMiddleware
from app.chat.model import ReasoningChatOpenAI, build_chat_model
from app.chat.workspace import ChatPrincipal, build_backend
from app.config import settings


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


async def test_disabled_agent_does_not_build_graph(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """模型未启用时在运行入口明确拒绝执行，不把空客户端传入图构建器。"""
    from app.chat import agent as module
    from app.chat.context import PreparedTurn
    from app.chat.schemas import RunResult

    def disabled_model(cfg: Any, *, enable_thinking: bool) -> None:
        """模拟未配置文本模型的正常启动状态。"""
        return None

    monkeypatch.setattr(module, "build_chat_model", disabled_model)
    agent = module.TutorAgent(extra_tools=[])
    assert not agent.enabled
    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    backend = build_backend(principal, skills_dir=tmp_path / "skills", shell_timeout=2)
    try:
        with pytest.raises(RuntimeError, match="对话能力未启用"):
            _ = [
                event
                async for event in agent.stream_run(PreparedTurn(principal, []), RunResult(), backend)
            ]
    finally:
        await backend.close()


@pytest.mark.parametrize("enable_thinking", [False, True])
async def test_agent_selects_model_for_current_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, enable_thinking: bool
) -> None:
    """每轮按思考开关选择真实客户端，另一客户端不会接收到普通推理请求。"""
    from app.chat import agent as module
    from app.chat.context import PreparedTurn
    from app.chat.schemas import RunResult

    models = {
        enabled: BoundModel(messages=iter([AIMessage(content=f"thinking={enabled}")]))
        for enabled in (False, True)
    }

    def build_model(cfg: Any, *, enable_thinking: bool) -> BoundModel:
        """用两个独立的离线客户端验证生产选择路径。"""
        return models[enable_thinking]

    monkeypatch.setattr(module, "build_chat_model", build_model)
    skills = tmp_path / "skills"
    skills.mkdir()
    agent = module.TutorAgent(cfg=replace(settings, skills_dir=skills), extra_tools=[])
    assert agent.enabled
    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2)
    result = RunResult()
    try:
        prepared = PreparedTurn(principal, [HumanMessage(content="问题")], enable_thinking)
        _ = [event async for event in agent.stream_run(prepared, result, backend)]
        assert result.final_message is not None
        assert result.final_message.content == f"thinking={enable_thinking}"
    finally:
        await backend.close()


async def test_delegation_does_not_inherit_parent_private_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """通过真实 task 调用确认子代理不继承主代理记忆、摘要会话和模型额度状态。"""
    from deepagents.middleware import subagents

    from app.chat.agent import build_graph
    from app.chat.schemas import RunResult

    child_states: list[dict[str, Any]] = []

    class CaptureState(AgentMiddleware):
        """在子代理中间件执行前记录框架实际传入的状态。"""

        async def abefore_agent(self, state: AgentState, runtime: Runtime) -> None:
            """观测初始状态，不修改子代理的执行结果。"""
            child_states.append(dict(state))

    def capture(*args: Any, **kwargs: Any) -> Any:
        """只为真实子图附加状态观测器，保留原有装配和执行。"""
        kwargs["middleware"] = [CaptureState(), *kwargs["middleware"]]
        return create_agent(*args, **kwargs)

    monkeypatch.setattr(subagents, "create_agent", capture)
    skills = tmp_path / "skills"
    skills.mkdir()
    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2)
    model = BoundModel(messages=iter([
        AIMessage(
            content="",
            tool_calls=[{
                "id": "delegate", "name": "task",
                "args": {"subagent_type": "worker", "description": "检查工作区"},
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
    result = RunResult()
    try:
        graph = build_graph(
            model, model, backend=backend, principal=principal,
            result=result, cfg=replace(settings, skills_dir=skills), tools=[],
        )
        await graph.ainvoke(
            {"messages": [HumanMessage(content="检查工作区")], **private_state}, context=principal
        )
        assert len(child_states) == 1
        assert not private_state.keys() & child_states[0].keys()
        assert result.final_message is not None and result.final_message.content == "主代理完成"
    finally:
        await backend.close()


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
async def test_guard_only_prechecks_and_preserves_calls(command: str, denied: bool) -> None:
    """预检只拦明显误操作，违规调用不会到达真实工具。"""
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

    result = await guard_tool_call.awrap_tool_call(request, execute)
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
    name: str, args: dict[str, Any]
) -> None:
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
        await guard_tool_call.awrap_tool_call(request, validate)


async def test_tokens_count_effective_request_without_state_usage_anchors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """系统提示、完整 Schema、正文、摘要、参数和结果都按同一估算口径统计。"""
    from app.chat.middleware import tokens as tokens_mod

    frames: list[dict[str, Any]] = []
    monkeypatch.setattr(tokens_mod, "get_stream_writer", lambda: frames.append)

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
    for usage in ({"input_tokens": 800, "output_tokens": 120, "total_tokens": 920}, None):
        response = ModelResponse(result=[AIMessage(content="answer", usage_metadata=usage)])

        async def handle(req: ModelRequest) -> ModelResponse:
            """返回供应商原始响应。"""
            assert req is request
            return response

        assert await ContextTokenMiddleware("tutor").awrap_model_call(request, handle) is response
        assert frames[-1]["context_tokens"] == sum(expected.values())
        assert frames[-1]["context_breakdown"] == expected
        for key in ("input_tokens", "output_tokens", "total_tokens"):
            assert frames[-1][key] == (usage[key] if usage else None)
    assert request.state == {"context_tokens": 999999}


async def test_token_stream_preserves_other_middleware_commands(tmp_path: Path) -> None:
    """统计不创建 State 更新，框架照常合并外层 Command。"""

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

    graph = create_agent(
        model=BoundModel(messages=iter([AIMessage(content="完成")])),
        middleware=[MarkState(), ContextTokenMiddleware("tutor")],
    )
    output = await graph.ainvoke({"messages": [HumanMessage(content="问题")]})
    assert [message.content for message in output["messages"]] == ["问题", "完成", "附加标记"]
    assert "context_tokens" not in output


@pytest.mark.parametrize(
    ("provider", "off_patch", "on_patch"),
    [
        (
            "spark",
            {"extra_body": {"thinking": {"type": "disabled"}}},
            {"extra_body": {"thinking": {"type": "enabled"}}},
        ),
        (
            " DeepSeek ",
            {"extra_body": {"thinking": {"type": "disabled"}}},
            {"extra_body": {"thinking": {"type": "enabled"}}},
        ),
        (
            "llamacpp",
            {
                "reasoning_effort": "none",
                "extra_body": {"chat_template_kwargs": {"enable_thinking": False}},
            },
            {"extra_body": {"chat_template_kwargs": {"enable_thinking": True}}},
        ),
        ("openai", None, None),
        ("", None, None),
    ],
)
def test_build_chat_model_by_provider(
    provider: str,
    off_patch: dict[str, Any] | None,
    on_patch: dict[str, Any] | None,
) -> None:
    """验证模型客户端按供应商协议直接设置开启和关闭思考的请求参数。

    Args:
        provider: 供应商标识，包括大小写和空白归一化场景。
        off_patch: 关闭思考时预期的请求参数。
        on_patch: 开启思考时预期的请求参数。
    """
    cfg = replace(
        settings,
        text_model=replace(
            settings.text_model,
            provider=provider,
            base_url="http://127.0.0.1:9999/v1",
            api_key="test-key",
            model_name="demo-model",
        ),
    )
    off_model = build_chat_model(cfg, enable_thinking=False)
    on_model = build_chat_model(cfg, enable_thinking=True)
    assert off_model is not None and on_model is not None
    assert off_model.streaming and off_model.stream_usage
    assert off_model.stream_chunk_timeout == min(cfg.text_model.timeout, 120.0)
    assert off_model.max_tokens == cfg.text_model.max_output_tokens
    assert off_model.max_retries == 0
    assert off_model.extra_body == (off_patch.get("extra_body") if off_patch else None)
    assert off_model.reasoning_effort == (off_patch.get("reasoning_effort") if off_patch else None)
    assert on_model.extra_body == (on_patch.get("extra_body") if on_patch else None)
    assert on_model.reasoning_effort == (on_patch.get("reasoning_effort") if on_patch else None)


def test_reasoning_chat_openai_extraction_and_current_turn_roundtrip() -> None:
    """验证 ReasoningChatOpenAI 提取流式/非流式思考文本，且仅在当前轮回传 reasoning_content。"""
    client = ReasoningChatOpenAI(
        model="spark-x2.6", api_key="test-key", base_url="http://127.0.0.1:9999/v1"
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
    assert merged.additional_kwargs["reasoning_content"] == "先分析再总结"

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
        additional_kwargs={"reasoning_content": "当前轮推理"},
    )
    payload = client._get_request_payload(
        [
            HumanMessage(content="旧问题"),
            old_ai,
            HumanMessage(content="新问题"),
            cur_tool_ai,
            ToolMessage(content="结果", tool_call_id="t1", name="web_search"),
        ]
    )
    assert "reasoning_content" not in payload["messages"][1]
    assert payload["messages"][3]["reasoning_content"] == "当前轮推理"


@pytest.mark.parametrize(
    "error_type,recoverable",
    [
        (ToolException, True),
        (FileNotFoundError, True),
        (PermissionError, True),
        (ValueError, False),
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

    middleware = ToolResultMiddleware()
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
    """整理 ToolMessage 和 Command 时保留 artifact、控制字段及重复更新。"""
    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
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

    result = await ToolResultMiddleware().awrap_tool_call(request, handle)
    assert result.goto == "next" and result.graph == Command.PARENT
    messages = result.update[0][1] if tuple_update else result.update["messages"]
    assert messages[0].content == original.content and messages[0].status == "error"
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
    from app.chat.middleware import trace as module
    from app.chat.schemas import RunResult

    events = []
    monkeypatch.setattr(module, "get_stream_writer", lambda: events.append)
    monkeypatch.setattr(
        module,
        "get_config",
        lambda: {"metadata": {"langgraph_step": 3, "lc_subagent_tool_call_id": "task1"}},
    )
    monkeypatch.setattr(module, "WAIT_INTERVAL", 0.005)
    trace = module.TraceMiddleware(
        "worker",
        result=RunResult(),
        principal=ChatPrincipal("u", "c", tmp_path, tmp_path / "mem"),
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

    method = trace.awrap_model_call if phase == "model" else trace.awrap_tool_call
    if outcome == "completed":
        await method(request, handle)
    else:
        with pytest.raises(RuntimeError if outcome == "failed" else asyncio.CancelledError):
            await method(request, handle)
    before = len(events)
    await asyncio.sleep(0.015)
    assert len(events) == before
    assert sum(event["state"] != "running" for event in events) == 1
    assert events[-1]["state"] == outcome and all(
        event["parent_call_id"] == "task1" for event in events
    )


@pytest.mark.parametrize("tool_count", [0, 3, 38, 40])
async def test_production_graph_model_quota_and_chunked_files(
    tmp_path: Path, tool_count: int
) -> None:
    """真实图可完成 38 次工具调用；持续决策由模型额度而非错误的图步数截断。"""
    from langchain.agents.middleware.model_call_limit import ModelCallLimitExceededError

    from app.chat.agent import TutorAgent
    from app.chat.context import PreparedTurn
    from app.chat.schemas import RunResult

    skills = tmp_path / "skills"
    skills.mkdir()
    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "mem")
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2)
    (principal.memory_dir / "AGENTS.md").write_text("学习者")
    cfg = replace(settings, skills_dir=skills, chat=replace(settings.chat, max_steps=40))
    responses = []
    offset = 0
    for i in range(tool_count):
        content = str(i) + "\n"
        payload = {"file_path": str(principal.workspace_dir / "out.txt"), "content": content}
        if i == 0:
            name, args = "write_file", payload
        else:
            name, args = "append_file", {**payload, "offset": offset}
        offset += len(content.encode())
        responses.append(
            AIMessage(content="", tool_calls=[{"name": name, "id": f"c{i}", "args": args}])
        )
    responses.append(AIMessage(content="完成", id="full-native"))

    class Fake(FakeMessagesListChatModel):
        """支持绑定工具的有序假模型。"""

        def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
            """直接使用脚本响应。"""
            return self

    agent = TutorAgent(model=Fake(responses=responses), cfg=cfg, extra_tools=[])
    result = RunResult()
    if tool_count == 40:
        with pytest.raises(ModelCallLimitExceededError):
            _ = [
                event
                async for event in agent.stream_run(
                    PreparedTurn(principal, [HumanMessage(content="写文件")]), result, backend
                )
            ]
    else:
        events = [
            event
            async for event in agent.stream_run(
                PreparedTurn(principal, [HumanMessage(content="写文件")]), result, backend
            )
        ]
        assert result.final_message.id == "full-native"
        tool_events = [
            data for kind, data in events if kind == "progress" and data["phase"] == "tool"
        ]
        for i in range(tool_count):
            lifecycle = [data["state"] for data in tool_events if data["call_id"] == f"c{i}"]
            assert lifecycle == ["running", "completed"]
    if tool_count:
        assert len((principal.workspace_dir / "out.txt").read_text().splitlines()) == tool_count
    await backend.close()


async def test_production_parallel_subagents_have_progress_and_separate_usage(
    tmp_path: Path,
) -> None:
    """并行子代理进度具有关联，正文和 usage 不污染主回答。"""
    from app.chat.agent import TutorAgent
    from app.chat.context import PreparedTurn
    from app.chat.schemas import RunResult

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
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2)
    (principal.memory_dir / "AGENTS.md").write_text("学习者")
    result = RunResult()
    agent = TutorAgent(model=model, cfg=replace(settings, skills_dir=skills), extra_tools=[])
    events = [
        event
        async for event in agent.stream_run(
            PreparedTurn(principal, [HumanMessage(content="问题")]), result, backend
        )
    ]
    assert result.total_tokens == 10 and result.final_message.content == "最终回答"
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
    await backend.close()


@pytest.mark.parametrize("agent_name", ["tutor", "worker"])
async def test_production_agent_configures_missing_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agent_name: str
) -> None:
    """用假模型和本地安装脚本验证主子代理可发现缺失、安装并跨 Shell 使用依赖。"""
    from app.chat.agent import TutorAgent
    from app.chat.context import PreparedTurn
    from app.chat.middleware import trace as trace_module
    from app.chat.schemas import RunResult

    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    skills = tmp_path / "skills"
    skills.mkdir()
    backend = build_backend(principal, skills_dir=skills, shell_timeout=10)
    (principal.memory_dir / "AGENTS.md").write_text("学习者", encoding="utf-8")
    # 本地文件模拟下载包，真实执行的安装脚本只写临时工作区，不访问网络或包管理器。
    (principal.workspace_dir / ".tmp/package").write_text(
        '#!/usr/bin/env bash\nprintf "dependency-ready\\n"\n', encoding="utf-8"
    )
    (principal.workspace_dir / ".tmp/install.sh").write_text(
        'mkdir -p "$WORKSPACE/.deps/bin"\n'
        'cp "$WORKSPACE/.tmp/package" "$WORKSPACE/.deps/bin/chat-env-test-command"\n'
        'chmod u+x "$WORKSPACE/.deps/bin/chat-env-test-command"\n'
        "printf 'installed\\n'\n",
        encoding="utf-8",
    )
    commands = [
        'PATH="$WORKSPACE/.deps/bin:$PATH" command -v chat-env-test-command',
        'bash "$WORKSPACE/.tmp/install.sh"',
        'export PATH="$WORKSPACE/.deps/bin:$PATH"; command -v chat-env-test-command && '
        "chat-env-test-command > output/verified.txt && cat output/verified.txt",
    ]
    responses = [
        AIMessage(
            content="",
            tool_calls=[{"id": f"env-{i}", "name": "execute", "args": {"command": command}}],
        )
        for i, command in enumerate(commands)
    ]
    responses.append(AIMessage(content="环境已配置并完成验证"))
    if agent_name == "worker":
        responses.insert(
            0,
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "delegate-env",
                        "name": "task",
                        "args": {"subagent_type": "worker", "description": "配置环境并验证"},
                    }
                ],
            ),
        )
        responses.append(AIMessage(content="环境已配置并完成验证"))
    logs: list[tuple[str, str, str]] = []

    def capture_log(action: str, detail: str = "", **kwargs: Any) -> None:
        """收集真实工具链生成的日志，确认安装没有绕过 Trace。"""
        if kwargs.get("phase") == "tool" and kwargs.get("name") == "execute":
            logs.append((kwargs["agent_name"], action, detail))

    monkeypatch.setattr(trace_module, "log", capture_log)
    result = RunResult()
    agent = TutorAgent(
        model=BoundModel(messages=iter(responses)),
        cfg=replace(settings, skills_dir=skills),
        extra_tools=[],
    )
    try:
        events = [
            event
            async for event in agent.stream_run(
                PreparedTurn(principal, [HumanMessage(content="完成需要额外环境的任务")]),
                result,
                backend,
            )
        ]
    finally:
        await backend.close()
    progress = [
        data
        for kind, data in events
        if kind == "progress" and data["name"] == "execute" and data["state"] != "running"
    ]
    assert [data["state"] for data in progress] == ["failed", "completed", "completed"]
    assert {data["agent"] for data in progress} == {agent_name}
    assert {data["parent_call_id"] for data in progress} == (
        {"delegate-env"} if agent_name == "worker" else {None}
    )
    assert "installed" in progress[1]["result"] and "dependency-ready" in progress[2]["result"]
    terminal_logs = [entry for entry in logs if "耗时" in entry[1]]
    assert len(terminal_logs) == 3
    for command, data, (name, action, detail) in zip(commands, progress, terminal_logs):
        assert name == agent_name and command in detail
        assert trace_module.duration(data["elapsed_ms"]) in action
        assert trace_module.indent(data["result"]) in detail
    assert (principal.workspace_dir / "output/verified.txt").read_text() == "dependency-ready\n"
    assert result.final_message.content == "环境已配置并完成验证"
    assert not backend.default.executions and not backend.default.pending


async def test_production_stack_uses_official_context_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """检查真正编译的主子图，确保各组件只有一份且实际装配顺序正确。"""
    from deepagents.middleware import subagents

    from app.chat import agent as module
    from app.chat.schemas import RunResult

    stacks = {}
    prompts: dict[str, str] = {}

    def capture(*args: Any, **kwargs: Any) -> Any:
        """保留真实框架装配，并收集实际中间件列表。"""
        assert kwargs["name"] not in stacks, "同一代理图不应重复编译"
        stacks[kwargs["name"]] = kwargs["middleware"]
        prompts[kwargs["name"]] = kwargs["system_prompt"]
        return create_agent(*args, **kwargs)

    monkeypatch.setattr(module, "create_agent", capture)
    monkeypatch.setattr(subagents, "create_agent", capture)
    skills = tmp_path / "skills"
    skills.mkdir()
    principal = ChatPrincipal("u", "c", tmp_path / "ws", tmp_path / "mem")
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2)
    model = BoundModel(messages=iter([AIMessage(content="ok")]))
    module.build_graph(
        model,
        model,
        backend=backend,
        principal=principal,
        result=RunResult(),
        cfg=replace(settings, skills_dir=skills),
        tools=[],
    )
    for name in ("tutor", "explorer", "worker"):
        if name == "explorer":
            assert "Incremental File Writing" not in prompts[name]
            assert "严格只读，不修改任何文件" in prompts[name]
            filesystem = next(m for m in stacks[name] if m.name == "FilesystemMiddleware")
            assert "execute" not in {tool.name for tool in filesystem.tools}
        else:
            assert prompts[name].count("## Incremental File Writing") == 1
            assert "按需配置运行环境" in prompts[name]
            filesystem = next(m for m in stacks[name] if m.name == "WorkspaceFilesystemMiddleware")
            execute = next(tool for tool in filesystem.tools if tool.name == "execute")
            assert "自行下载、安装、配置并验证" in execute.description
        names = [middleware.name for middleware in stacks[name]]
        assert len(names) == len(set(names))
        assert (
            names.index("SummarizationMiddleware")
            < names.index("ContextEditingMiddleware")
            < names.index("ContextTokenMiddleware")
        )
        assert (
            names.index("TraceMiddleware")
            < names.index("ToolResultMiddleware")
            < names.index("guard_tool_call")
        )
        assert (
            names.count("ModelCallLimitMiddleware") == 1
            and names.count("ModelRetryMiddleware") == 1
        )
    await backend.close()


@pytest.mark.parametrize("outcome", ["completed", "failed_before_chunk", "failed_after_chunk"])
async def test_real_stream_retry_uses_lifecycle_even_with_same_message_id(
    tmp_path: Path, db_session: AsyncSession, outcome: str
) -> None:
    """同 ID 重试只展示并保存本次正文，无新分片就失败时不能保存已撤回内容。"""
    from langchain_core.exceptions import ModelTimeoutError
    from langchain_core.outputs import ChatGenerationChunk

    from app.chat import repo
    from app.chat.agent import TutorAgent
    from app.chat.context import PreparedTurn
    from app.chat.schemas import RunResult
    from app.chat.service import ChatService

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
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2)
    (principal.memory_dir / "AGENTS.md").write_text("学习者")
    model = Retrying(messages=iter([]))
    result = RunResult()
    cfg = replace(
        settings, skills_dir=skills, text_model=replace(settings.text_model, max_retries=1)
    )
    agent = TutorAgent(model=model, cfg=cfg, extra_tools=[])
    events = []

    async def collect() -> None:
        """保留失败前的流事件，用于检查重试撤回是否只发生一次。"""
        async for event in agent.stream_run(
            PreparedTurn(principal, [HumanMessage(content="问题")]), result, backend
        ):
            events.append(event)

    try:
        if outcome == "completed":
            await collect()
            assert result.final_message.content == "完整答案" and result.partial_text == ""
        else:
            with pytest.raises(ModelTimeoutError, match="重试失败"):
                await collect()
            expected = "本次残片" if outcome == "failed_after_chunk" else ""
            assert result.partial_text == expected and result.final_message is None
            conv = await repo.create_conversation(db_session, "u")
            user = await repo.save_user_turn(db_session, conv, content="问题", input_context=[])
            await db_session.commit()
            result.status, result.error = "failed", "生成失败"
            await ChatService(agent=agent).save_result(
                conv, result, user_message_id=user.id, regenerate=False
            )
            rows = await repo.list_messages(db_session, conv.id)
            assert rows[-1].content == (expected or "生成失败")
        assert model.attempts == 2
    finally:
        await backend.close()
    resets = [
        data
        for kind, data in events
        if kind == "message" and data.get("reset") and data["text"] == ""
    ]
    assert len(resets) == 1


@pytest.mark.parametrize("failure", ["invalid_tool", "empty_summary"])
async def test_invalid_model_results_never_become_success(tmp_path: Path, failure: str) -> None:
    """非法工具协议和空摘要明确失败，不产生完整回答或成功摘要进度。"""
    from app.chat.agent import build_graph
    from app.chat.schemas import RunResult
    from app.chat.stream import stream_graph

    skills = tmp_path / "skills"
    skills.mkdir()
    principal = ChatPrincipal("u", "c", tmp_path / "ws", tmp_path / "mem")
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2)
    (principal.memory_dir / "AGENTS.md").write_text("学习者")
    result = RunResult()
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
    summary = BoundModel(messages=iter([AIMessage(content="")]))
    cfg = replace(settings, skills_dir=skills)
    if failure == "empty_summary":
        history = [HumanMessage(content="旧历史" * 1000) for _ in range(8)] + history
        cfg = replace(
            cfg, text_model=replace(cfg.text_model, context_window=16000, max_output_tokens=512)
        )
    graph = build_graph(
        model, summary, backend=backend, principal=principal, result=result, cfg=cfg, tools=[]
    )
    events = []
    with pytest.raises(ValueError, match="无法解析|有效摘要"):
        async for event in stream_graph(
            graph,
            history,
            result,
            max_steps=40,
            context_window=cfg.text_model.context_window,
            principal=principal,
        ):
            events.append(event)
    assert result.final_message is None
    if failure == "empty_summary":
        terminal = [
            data["state"]
            for kind, data in events
            if kind == "progress" and data["name"] == "summary" and data["state"] != "running"
        ]
        assert terminal == ["failed"]
    await backend.close()


async def test_trace_shell_failure_keeps_original_head_and_tail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """非零退出码、原始输出首尾同时进入日志和 progress.result。"""
    from app.chat.middleware import trace as module
    from app.chat.schemas import RunResult

    frames: list[dict[str, Any]] = []
    logs: list[str] = []
    monkeypatch.setattr(module, "get_stream_writer", lambda: frames.append)
    monkeypatch.setattr(module, "get_config", lambda: {"metadata": {}})
    trace = module.TraceMiddleware(
        "tutor",
        result=RunResult(),
        principal=ChatPrincipal("u", "c", tmp_path, tmp_path / "memory"),
    )

    def capture(action: str, detail: str = "", **kwargs: Any) -> None:
        """记录真实 Trace 生成的日志内容。"""
        logs.append(action + detail)

    trace.log = capture
    request = ToolCallRequest(
        tool_call={"name": "execute", "id": "failure", "args": {"command": "node test.cjs"}},
        tool=None,
        state={},
        runtime=None,
    )

    async def handler(request: ToolCallRequest) -> ToolMessage:
        """返回带前缀长列表和末尾真实错误的失败结果。"""
        return ToolMessage(
            content=f"START {tmp_path}/file password=secret\n"
            + "listing " * 500
            + "\nMODULE_NOT_FOUND",
            name="execute",
            tool_call_id="failure",
            artifact={"exit_code": 7},
        )

    result = await trace.awrap_tool_call(request, handler)
    assert result.artifact == {"exit_code": 7}
    summary = frames[-1]["result"]
    assert frames[-1]["state"] == "failed"
    for text in [summary, logs[-1]]:
        assert "exit_code=7" in text and "START" in text and "MODULE_NOT_FOUND" in text
        assert str(tmp_path) in text and "password=secret" in text


def test_trace_previews_are_multiline_and_bounded() -> None:
    """参数与结果保留换行，截断标明长度，Todo 不丢条目。"""
    from app.chat.middleware.trace import format_todos, model_result, preview

    assert preview("第一行\n第二行") == "第一行\n第二行"
    text = "\n".join(f"第 {n} 行" for n in range(20))
    head = preview(text)
    tail = preview(text, tail=True)
    assert "第 5 行" in head and "第 6 行" not in head and "预览已截断" in head
    assert "第 19 行" in tail and "第 0 行" not in tail
    assert "原文 3,000 字符" in preview("x" * 3000)
    todos = [
        {"status": "pending", "content": "待办"},
        {"status": "in_progress", "content": "执行"},
        {"status": "completed", "content": "完成"},
    ]
    assert format_todos(todos).splitlines() == ["[待执行] 待办", "[进行中] 执行", "[已完成] 完成"]
    assert "输入 未提供" in model_result(AIMessage(content="回答"))
    assert "输入 16,270" in model_result(
        AIMessage(
            content="",
            usage_metadata={"input_tokens": 16270, "output_tokens": 285, "total_tokens": 16555},
        )
    )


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
    from app.chat.middleware.trace import duration

    assert duration(elapsed_ms) == text


async def test_trace_error_keeps_model_context_and_protocol_ids(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """模型错误显示真实名称与超时配置，调用关联仍保留在 SSE 中。"""
    from langchain_openai import ChatOpenAI

    from app.chat.middleware import trace as module
    from app.chat.schemas import RunResult

    frames: list[dict[str, Any]] = []
    logs: list[str] = []
    monkeypatch.setattr(module, "get_stream_writer", lambda: frames.append)
    monkeypatch.setattr(module, "get_config", lambda: {"metadata": {}})
    trace = module.TraceMiddleware(
        "tutor",
        result=RunResult(),
        principal=ChatPrincipal("u", "c", tmp_path, tmp_path / "mem"),
    )

    def capture(action: str, detail: str = "", **kwargs: Any) -> None:
        """记录展示文本，不改变协议数据。"""
        logs.append(action + detail)

    async def fail(request: ModelRequest) -> ModelResponse:
        """模拟请求超时而不调用真实模型。"""
        raise TimeoutError("连接读取超过时限")

    trace.log = capture
    model = ChatOpenAI(model="test-model", api_key="unused", timeout=300)
    request = ModelRequest(model=model, messages=[], state={}, runtime=None)
    with pytest.raises(TimeoutError):
        await trace.awrap_model_call(request, fail)
    assert "test-model" in logs[-1] and "300" in logs[-1]
    assert "连接读取超过时限" in logs[-1]
    assert frames[-1]["state"] == "failed"
    assert frames[-1]["call_id"] not in logs[-1]


@pytest.mark.parametrize("agent", ["tutor", "worker"])
@pytest.mark.parametrize(
    "name", ["read_file", "write_file", "edit_file", "execute", "write_todos", "custom_tool"]
)
async def test_tool_terminal_log_matches_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agent: str, name: str
) -> None:
    """结束日志复用进度参数、结果和耗时，原始执行参数及返回元数据不变。"""
    from app.chat.middleware import trace as module
    from app.chat.schemas import RunResult

    frames: list[dict[str, Any]] = []
    logs: list[tuple[str, str, dict[str, Any]]] = []
    clock = [100.0]
    monkeypatch.setattr(module, "get_stream_writer", lambda: frames.append)
    monkeypatch.setattr(
        module, "get_config", lambda: {"metadata": {"lc_subagent_tool_call_id": "parent"}}
    )
    monkeypatch.setattr(module.time, "perf_counter", lambda: clock[0])
    trace = module.TraceMiddleware(
        agent,
        result=RunResult(),
        principal=ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory"),
    )

    def capture(action: str, detail: str = "", **kwargs: Any) -> None:
        """保留结束日志的字段，独立于终端版式进行核对。"""
        logs.append((action, detail, kwargs))

    trace.log = capture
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
    action, detail, fields = logs[-1]
    assert (
        end["elapsed_ms"] == 1250
        and action == f"已完成 · 耗时 {module.duration(end['elapsed_ms'])}"
    )
    assert fields["name"] == name and fields["phase"] == "tool"
    assert "参数：" in detail and "结果：" in detail
    assert module.indent(end["result"]) in detail
    for key, value in start["args"].items():
        text = (
            module.format_todos(value)
            if key == "todos"
            else value
            if isinstance(value, str)
            else json.dumps(value, ensure_ascii=False, indent=2)
        )
        assert f"      {key}:\n" + module.indent(text, 8) in detail
    if name == "write_todos":
        assert start["args"]["todos"] == args["todos"]
        assert end["result"] == "任务计划已更新，共 1 项"
    elif name == "custom_tool":
        assert "无参数" in detail
    else:
        assert start["args"]["content"].endswith("…") and len(start["args"]["content"]) == 301
        skills_path = str(tmp_path / "custom-skills" / "SKILL.md")
        assert start["args"]["nested"] == {"api-key": "private", "path": skills_path}
    assert "call-hidden" not in detail
    if name not in {"write_todos", "custom_tool"}:
        assert str(tmp_path) in detail and "private" in detail
    assert end["call_id"] == "call-hidden" and end["parent_call_id"] == "parent"
    assert trace.result.transcript[-1].artifact == message.artifact
    assert trace.result.transcript[-1].additional_kwargs["elapsed_ms"] == end["elapsed_ms"]


@pytest.mark.parametrize("content", ["", "<no output>"])
async def test_shell_no_output_has_explicit_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: str
) -> None:
    """无命令输出时，日志和前端均显示明确的无输出说明。"""
    from app.chat.middleware import trace as module
    from app.chat.schemas import RunResult

    frames: list[dict[str, Any]] = []
    logs: list[str] = []
    monkeypatch.setattr(module, "get_stream_writer", lambda: frames.append)
    monkeypatch.setattr(module, "get_config", lambda: {"metadata": {}})
    trace = module.TraceMiddleware(
        "tutor",
        result=RunResult(),
        principal=ChatPrincipal("u", "c", tmp_path, tmp_path / "memory"),
    )

    def capture(action: str, detail: str = "", **kwargs: Any) -> None:
        """收集结束日志。"""
        logs.append(action + detail)

    async def handler(request: ToolCallRequest) -> ToolMessage:
        """返回原始空输出消息。"""
        return ToolMessage(content=content, tool_call_id="empty", name="execute")

    trace.log = capture
    await trace.awrap_tool_call(
        ToolCallRequest(
            tool_call={"name": "execute", "id": "empty", "args": {"command": "true"}},
            tool=None,
            state={},
            runtime=None,
        ),
        handler,
    )
    assert frames[-1]["result"] == "无输出" and "无输出" in logs[-1]
    assert trace.result.transcript[-1].content == content


@pytest.mark.parametrize(
    "outcome", ["completed", "failed", "sudo_required", "download_failed", "timeout", "cancelled"]
)
async def test_actual_bash_trace_has_one_complete_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    """假安装的成功、权限要求、下载失败、超时和取消均有唯一真实原因及结束日志。"""
    from app.chat.middleware import trace as module
    from app.chat.schemas import RunResult

    frames: list[dict[str, Any]] = []
    logs: list[str] = []
    monkeypatch.setattr(module, "get_stream_writer", lambda: frames.append)
    monkeypatch.setattr(module, "get_config", lambda: {"metadata": {}})
    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    backend = build_backend(principal, skills_dir=tmp_path / "skills", shell_timeout=2)
    trace = module.TraceMiddleware("worker", result=RunResult(), principal=principal)
    script = "printf '开始\\n'; " + (
        "sleep 10"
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
    (principal.workspace_dir / ".tmp/install.sh").write_text(script, encoding="utf-8")
    command = 'bash "$WORKSPACE/.tmp/install.sh"'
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
        """将真实 Shell 返回值交给 Trace，异常保留原样传播。"""
        response = await backend.aexecute(
            request.tool_call["args"]["command"], timeout=0.05 if outcome == "timeout" else 2
        )
        return ToolMessage(
            content=response.output,
            artifact={"exit_code": response.exit_code},
            name="execute",
            tool_call_id="bash-call",
        )

    trace.log = capture
    try:
        if outcome == "cancelled":
            task = asyncio.create_task(trace.awrap_tool_call(request, handler))
            await asyncio.sleep(0.03)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        elif outcome == "timeout":
            with pytest.raises(TimeoutError):
                await trace.awrap_tool_call(request, handler)
        else:
            await trace.awrap_tool_call(request, handler)
    finally:
        await backend.close()
    terminals = [event for event in frames if event["state"] != "running"]
    assert len(terminals) == 1 and len(logs) == 2
    end = terminals[0]
    assert end["state"] == {
        "timeout": "failed",
        "sudo_required": "failed",
        "download_failed": "failed",
    }.get(outcome, outcome)
    assert command in logs[-1] and module.duration(end["elapsed_ms"]) in logs[-1]
    assert module.indent(end["result"]) in logs[-1]
    if outcome == "timeout":
        assert "0.05 秒" in end["result"] and "开始" in end["result"]
    elif outcome == "cancelled":
        assert "取消信号" in end["result"]
    elif outcome == "failed":
        assert "exit_code=7" in end["result"] and "真实错误" in end["result"]
    elif outcome == "sudo_required":
        assert "exit_code=13" in end["result"] and "sudo/root" in end["result"]
    elif outcome == "download_failed":
        assert "exit_code=22" in end["result"] and "连接被拒绝" in end["result"]
        assert "sudo" not in end["result"] and "权限" not in end["result"]
    else:
        assert "开始" in end["result"] and "完成" in end["result"]
    assert not backend.default.executions
