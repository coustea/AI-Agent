"""ModelGate 客户端、模型规格获取、Token API 调用与 Usage 来源传递回归。"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import tool

from app.agent.harness.middleware.context import ToolHistoryMiddleware
from app.agent.runtime.contracts import ChatPrincipal, RunOutcome, StreamEvent
from app.agent.runtime.model import ReasoningChatOpenAI, configure_model_thinking
from app.agent.runtime.model_gate import (
    ModelGateClient,
    ModelGateError,
    ModelOption,
    ModelRuntime,
    ModelSpec,
    set_default_model_runtime,
)
from app.agent.runtime.stream import stream_graph
from app.core.config import settings


def _client(handler: Any) -> ModelGateClient:
    """构造注入 MockTransport 的 ModelGateClient 测试实例。"""
    return ModelGateClient(
        base_url="http://gateway.test/v1",
        api_key="mg_test_key",
        transport=httpx.MockTransport(handler),
    )


async def test_model_gate_client_spec_and_tokenize_contract() -> None:
    """按 ModelGate HTTP 契约查询模型规格并发送标准 Token 估算请求。"""
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """校验鉴权头并返回模型规格或 Token 计量响应。"""
        captured.append(request)
        assert request.headers["Authorization"] == "Bearer mg_test_key"
        if request.url.path == "/v1/models/spec":
            assert request.url.params["model"] == "demo/model"
            return httpx.Response(200, json={
                "model": "demo/model",
                "context_window": 131072,
                "max_output_tokens": 8192,
                "tokenizer": "heuristic",
                "supports_vision": False,
                "supports_tools": True,
                "input_budget": 115000,
                "thinking": {"supported": False},
            })
        assert request.url.path == "/v1/tokenize"
        payload = json.loads(request.content)
        assert payload["model"] == "demo/model"
        assert len(payload["messages"]) == 3
        assert payload["tools"][0]["function"]["name"] == "lookup"
        return httpx.Response(200, json={
            "model": "demo/model",
            "input_tokens": 30,
            "context_window": 131072,
            "max_output_tokens": 8192,
            "tokenizer": "heuristic",
            "input_budget": 115000,
            "estimated": True,
            "estimation_method": "heuristic",
            "message_tokens": [5, 10, 12],
            "tool_tokens": 3,
            "breakdown": {
                "system": 5, "tools": 3, "summary": 0,
                "user": 10, "assistant": 12, "tool_results": 0,
            },
            "media": {"images": 0, "tokens": 0, "exact": False},
        })

    client = _client(handler)
    try:
        spec = await client.spec("demo/model")
        assert spec == ModelSpec(
            model="demo/model",
            context_window=131072,
            max_output_tokens=8192,
            tokenizer="heuristic",
            supports_vision=False,
            supports_tools=True,
            input_budget=115000,
            thinking_supported=False,
        )
        result = await client.tokenize(
            "demo/model",
            [
                {"role": "system", "content": "规则"},
                {"role": "user", "content": "问题"},
                {"role": "assistant", "content": "回答"},
            ],
            [{"type": "function", "function": {"name": "lookup"}}],
        )
        assert result.input_tokens == 30
        assert result.input_budget == 115000
        assert result.message_tokens == (5, 10, 12)
        assert result.tool_tokens == 3
        assert result.breakdown == {
            "system": 5, "tools": 3, "summary": 0,
            "user": 10, "assistant": 12, "tool_results": 0,
        }
        assert result.estimated is True
        assert len(captured) == 2
    finally:
        await client.aclose()


async def test_model_gate_client_lists_models_and_rejects_invalid_catalog() -> None:
    """模型目录 RPC 返回 ModelOption，并严格校验 Provider/能力/数值字段。"""
    views: list[httpx.Request] = []
    options = [
        {
            "model": "nvidia/model-a",
            "provider": "nvidia",
            "context_window": 131072,
            "max_output_tokens": 8192,
            "input_budget": 115000,
            "supports_vision": True,
            "supports_tools": True,
            "supports_thinking": True,
        },
        {
            "model": "spark/model-b",
            "provider": "spark",
            "context_window": 65536,
            "max_output_tokens": 4096,
            "input_budget": 58000,
            "supports_vision": False,
            "supports_tools": True,
            "supports_thinking": False,
        },
    ]
    client = _client(lambda request: (views.append(request) or httpx.Response(200, json={"models": options})))
    try:
        assert await client.list_models() == (
            ModelOption(
                model="nvidia/model-a", provider="nvidia", context_window=131072,
                max_output_tokens=8192, input_budget=115000, supports_vision=True,
                supports_tools=True, supports_thinking=True,
            ),
            ModelOption(
                model="spark/model-b", provider="spark", context_window=65536,
                max_output_tokens=4096, input_budget=58000, supports_vision=False,
                supports_tools=True, supports_thinking=False,
            ),
        )
        assert len(views) == 1 and views[0].method == "GET" and views[0].url.path == "/v1/models"
    finally:
        await client.aclose()

    bad_client = _client(lambda request: httpx.Response(200, json={"models": [{"model": "missing-fields"}]}))
    try:
        with pytest.raises(ModelGateError, match="模型列表响应缺少必要字段"):
            await bad_client.list_models()
    finally:
        await bad_client.aclose()


async def test_model_gate_client_reports_unavailable_and_capability_errors() -> None:
    """ModelGate 不可用或返回错误时抛出显式错误，不伪造估算结果。"""
    client = _client(lambda request: httpx.Response(
        503, json={"error": {"message": "rate limiter unavailable"}},
    ))
    try:
        with pytest.raises(ModelGateError, match="HTTP 503"):
            await client.spec("demo/model")
        with pytest.raises(ModelGateError, match="HTTP 503"):
            await client.tokenize("demo/model", [], [])
    finally:
        await client.aclose()

    def broken_network(request: httpx.Request) -> httpx.Response:
        """模拟网关网络连接失败。"""
        raise httpx.ConnectError("connection refused", request=request)

    client = _client(broken_network)
    try:
        with pytest.raises(ModelGateError, match="ModelGate 不可用"):
            await client.spec("demo/model")
    finally:
        await client.aclose()


async def test_model_runtime_builds_breakdown_caches_and_serializes() -> None:
    """ModelRuntime 映射六类上下文构成、发送工具定义并缓存同一上下文的估算结果。"""
    calls: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """记录 tokenize 请求体并返回固定计量响应。"""
        from tests.token_support import _fake_breakdown_category

        payload = json.loads(request.content)
        calls.append(payload)
        count = len(payload["messages"])
        tokens = [10 + index for index in range(count)]
        tool_tokens = 8 if payload.get("tools") else 0
        breakdown = {
            "system": 0, "tools": tool_tokens, "summary": 0,
            "user": 0, "assistant": 0, "tool_results": 0,
        }
        for message, tokens_count in zip(payload["messages"], tokens, strict=True):
            breakdown[_fake_breakdown_category(message)] += tokens_count
        return httpx.Response(200, json={
            "model": "demo/model",
            "input_tokens": sum(tokens) + tool_tokens,
            "context_window": 131072,
            "max_output_tokens": 8192,
            "tokenizer": "heuristic",
            "input_budget": 115000,
            "estimated": True,
            "estimation_method": "heuristic",
            "message_tokens": tokens,
            "tool_tokens": tool_tokens,
            "breakdown": breakdown,
            "media": {"images": 0, "tokens": 0, "exact": False},
        })

    @tool
    def lookup(topic: str) -> str:
        """查询主题。"""
        return topic

    client = _client(handler)
    runtime = ModelRuntime(
        ModelSpec(
            model="demo/model",
            context_window=131072,
            max_output_tokens=8192,
            tokenizer="heuristic",
            supports_vision=False,
            supports_tools=True,
            input_budget=115000,
        ),
        client,
    )
    try:
        messages = [
            HumanMessage(content="历史摘要", additional_kwargs={"lc_source": "summarization"}),
            HumanMessage(content="问题"),
            AIMessage(content="回答", tool_calls=[{"id": "c1", "name": "lookup", "args": {"topic": "x"}}]),
            ToolMessage(content="结果", tool_call_id="c1", name="lookup"),
        ]
        system = SystemMessage(content="系统规则")
        counts = await runtime.tokenize_context(messages, system_message=system, tools=[lookup])
        assert counts.total == 68
        assert counts.breakdown == {
            "system": 10,
            "tools": 8,
            "summary": 11,
            "user": 12,
            "assistant": 13,
            "tool_results": 14,
        }
        assert counts.message_tokens == (11, 12, 13, 14)
        assert len(calls) == 1
        payload = calls[0]
        assert payload["messages"][0]["role"] == "system"
        assert "category" not in payload["messages"][0]
        assert payload["messages"][1]["category"] == "summary"
        assert "category" not in payload["messages"][2]
        assert payload["messages"][3]["tool_calls"][0]["function"]["name"] == "lookup"
        assert payload["messages"][4]["tool_call_id"] == "c1"
        assert payload["tools"][0]["function"]["name"] == "lookup"

        again = await runtime.tokenize_context(messages, system_message=system, tools=[lookup])
        assert again.breakdown == counts.breakdown
        assert len(calls) == 1

        text_tokens = await runtime.tokenize_text("摘要文本")
        assert text_tokens == 10
        assert calls[-1]["messages"] == [{"role": "user", "content": "摘要文本"}]
    finally:
        await client.aclose()


async def test_model_gate_failure_aborts_context_management() -> None:
    """上下文治理阶段 ModelGate 失败时显式抛错并停止转发模型调用。"""
    def failing(request: httpx.Request) -> httpx.Response:
        """模拟网关不可用连接错误。"""
        raise httpx.ConnectError("gateway down", request=request)

    client = _client(failing)
    runtime = ModelRuntime(
        ModelSpec(
            model="demo/model",
            context_window=131072,
            max_output_tokens=8192,
            tokenizer="heuristic",
            supports_vision=False,
            supports_tools=True,
            input_budget=115000,
        ),
        client,
    )
    called = False

    async def handler(_request: ModelRequest) -> ModelResponse:
        """记录下层模型处理器是否被错误调用。"""
        nonlocal called
        called = True
        return ModelResponse(result=[AIMessage(content="不应到达")])

    messages = [HumanMessage(content="问题")]
    request = ModelRequest(
        model=configure_model_thinking(ReasoningChatOpenAI(
            model="demo", api_key="k", base_url="http://127.0.0.1:1/v1", model_source="src",
        ), enable_thinking=False),
        messages=messages,
        tools=[],
        state={"messages": messages},
    )
    middleware = ToolHistoryMiddleware(trigger=1, runtime=runtime)
    try:
        with pytest.raises(ModelGateError, match="ModelGate 不可用"):
            await middleware.awrap_model_call(request, handler)
        assert called is False
    finally:
        await client.aclose()


async def test_usage_source_propagates_from_nonstream_and_stream_chunks() -> None:
    """模型响应中的 usage_source 不再被客户端读取或写入消息元数据（Usage 只来自网关查询）。"""
    async def handler(request: httpx.Request) -> httpx.Response:
        """返回带 usage_source 扩展字段的标准非流式响应。"""
        return httpx.Response(200, json={
            "id": "chatcmpl-1",
            "object": "chat.completion",
            "created": 1,
            "model": "demo-model",
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": "ok"},
                "finish_reason": "stop",
            }],
            "usage": {
                "prompt_tokens": 11,
                "completion_tokens": 7,
                "total_tokens": 18,
                "usage_source": "estimated",
            },
        })

    transport = httpx.MockTransport(handler)
    client = ReasoningChatOpenAI(
        model="demo-model",
        api_key="test-key",
        base_url="http://gateway.test/v1",
        model_source="current",
    )
    probe = client.model_copy(update={"streaming": False})
    async with httpx.AsyncClient(transport=transport) as http_client:
        probe.root_async_client = probe.root_async_client.copy(http_client=http_client)
        probe.async_client = probe.root_async_client.chat.completions
        message = await probe.ainvoke([HumanMessage(content="hi")])
    assert message.content == "ok"
    assert "usage_source" not in message.response_metadata

    chunk = client._convert_chunk_to_generation_chunk(
        {
            "id": "chunk",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "demo-model",
            "choices": [],
            "usage": {
                "prompt_tokens": 20,
                "completion_tokens": 5,
                "total_tokens": 25,
                "usage_source": "provider",
            },
        },
        AIMessageChunk,
        None,
    )
    assert chunk is not None
    assert "usage_source" not in chunk.message.response_metadata


async def test_usage_event_only_notifies_and_keeps_context_snapshot_from_tokenize(tmp_path: Any) -> None:
    """usage 事件只转发 agent/call_id 通知；context 事件与上下文快照只来自网关 tokenize。"""
    from tests.token_support import make_runtime
    from types import SimpleNamespace

    runtime = make_runtime()
    set_default_model_runtime(runtime)
    question = HumanMessage(content="问题")
    answer = AIMessage(content="回答")

    class Graph:
        def get_graph(self) -> Any:
            """返回供递归上限计算的最小节点数量。"""
            return SimpleNamespace(nodes={"model": None})

        async def astream(self, *args: Any, **kwargs: Any) -> Any:
            """模拟上下文、单次 Usage 与最终状态事件序列。"""
            yield (), "custom", {
                "type": "context", "agent": "tutor", "call_id": "m1",
                "estimated": True, "context_tokens": 120,
                "context_breakdown": {
                    "system": 20, "tools": 10, "summary": 0,
                    "user": 70, "assistant": 10, "tool_results": 10,
                },
            }
            yield (), "custom", {"type": "usage", "agent": "tutor", "call_id": "m1"}
            yield (), "values", {"messages": [question, answer]}

    outputs = [item async for item in stream_graph(
        Graph(),
        [question],
        principal=ChatPrincipal("u", "c", tmp_path, tmp_path / "memory"),
        cfg=settings,
        runtime=runtime,
    )]
    usage_event = next(item for item in outputs if isinstance(item, StreamEvent) and item.name == "usage")
    assert usage_event.data == {"type": "usage", "agent": "tutor", "call_id": "m1"}
    context_events = [
        item.data for item in outputs
        if isinstance(item, StreamEvent) and item.name == "context"
    ]
    # usage 通知不得伪造或改写 context 事件：上下文快照仅来自 /v1/tokenize 的 context 通知。
    assert len(context_events) == 1
    assert context_events[0]["context_tokens"] == 120
    assert context_events[0]["estimated"] is True
    assert "usage_source" not in context_events[0]
    outcome = next(item for item in outputs if isinstance(item, RunOutcome))
    assert outcome.context_tokens == 120

async def test_model_gate_spec_and_tokenize_require_positive_input_budget() -> None:
    """模型规格与 tokenize 响应缺少或给出非正 input_budget 时显式失败，不回退本地预算。"""
    def missing(request: httpx.Request) -> httpx.Response:
        """按路径返回缺失或非法 input_budget 的响应。"""
        if request.url.path == "/v1/models/spec":
            return httpx.Response(200, json={
                "model": "demo/model", "context_window": 131072, "max_output_tokens": 8192,
                "tokenizer": "heuristic", "supports_vision": False, "supports_tools": True,
            })
        return httpx.Response(200, json={
            "model": "demo/model", "input_tokens": 10, "context_window": 131072,
            "max_output_tokens": 8192, "tokenizer": "heuristic", "input_budget": 0,
            "estimated": True, "estimation_method": "heuristic", "message_tokens": [10],
            "tool_tokens": 0,
            "breakdown": {
                "system": 0, "tools": 0, "summary": 0,
                "user": 10, "assistant": 0, "tool_results": 0,
            },
        })

    client = _client(missing)
    try:
        with pytest.raises(ModelGateError, match="模型规格响应缺少必要字段"):
            await client.spec("demo/model")
        with pytest.raises(ModelGateError, match="Token 估算响应缺少必要字段"):
            await client.tokenize("demo/model", [{"role": "user", "content": "hi"}], [])
    finally:
        await client.aclose()


def test_model_runtime_rejects_non_positive_spec_budget() -> None:
    """ModelRuntime 只信任 ModelGate 返回的正数 input_budget，不自行推导本地预算。"""
    from tests.token_support import FakeTokenClient

    spec = ModelSpec(
        model="demo/model", context_window=1000, max_output_tokens=100,
        tokenizer="heuristic", supports_vision=True, supports_tools=True,
        input_budget=0,
    )
    with pytest.raises(ModelGateError, match="输入预算"):
        ModelRuntime(spec, FakeTokenClient(spec))


async def test_tokenize_requires_consistent_breakdown() -> None:
    """breakdown 缺失、键不全、非整数、负数或总和与 input_tokens 不符时均显式失败。"""
    valid = {"system": 5, "tools": 0, "summary": 0, "user": 5, "assistant": 0, "tool_results": 0}

    def make_payload(**overrides: Any) -> dict[str, Any]:
        """构造带固定 breakdown 的 tokenize 响应并按用例覆盖字段。"""
        payload: dict[str, Any] = {
            "model": "demo/model", "input_tokens": 10, "context_window": 1000,
            "max_output_tokens": 100, "tokenizer": "heuristic", "input_budget": 900,
            "estimated": True, "estimation_method": "heuristic",
            "message_tokens": [10], "tool_tokens": 0, "breakdown": dict(valid),
        }
        payload.update(overrides)
        return payload

    bad_payloads = [
        make_payload(breakdown=None),
        make_payload(breakdown={key: value for key, value in valid.items() if key != "summary"}),
        make_payload(breakdown={**valid, "user": True}),
        make_payload(breakdown={**valid, "user": -1, "assistant": 6}),
        make_payload(breakdown={**valid, "user": 4}),
        make_payload(breakdown={**valid, "extra": 0}),
    ]
    for payload in bad_payloads:
        client = _client(lambda request, payload=payload: httpx.Response(200, json=payload))
        try:
            with pytest.raises(ModelGateError, match="Token 估算响应缺少必要字段"):
                await client.tokenize("demo/model", [{"role": "user", "content": "hi"}], [])
        finally:
            await client.aclose()


async def test_runtime_uses_gateway_breakdown_verbatim() -> None:
    """上下文构成完全采信网关 breakdown，不按本地消息类型重算。"""
    gateway_breakdown = {
        "system": 0, "tools": 0, "summary": 10,
        "user": 0, "assistant": 0, "tool_results": 0,
    }
    payload = {
        "model": "demo/model", "input_tokens": 10, "context_window": 1000,
        "max_output_tokens": 100, "tokenizer": "heuristic", "input_budget": 900,
        "estimated": True, "estimation_method": "heuristic",
        "message_tokens": [10], "tool_tokens": 0, "breakdown": gateway_breakdown,
    }
    client = _client(lambda request: httpx.Response(200, json=payload))
    spec = ModelSpec(
        model="demo/model", context_window=1000, max_output_tokens=100,
        tokenizer="heuristic", supports_vision=False, supports_tools=True, input_budget=900,
    )
    runtime = ModelRuntime(spec, client)
    try:
        counts = await runtime.tokenize_context([HumanMessage(content="问题")])
        assert counts.breakdown == gateway_breakdown
        assert counts.total == 10
    finally:
        await client.aclose()


async def test_tokenize_failure_is_hard_failure_without_local_fallback() -> None:
    """ModelGate tokenize 失败必须硬失败，不缓存伪造结果也不回退本地估算。"""
    from tests.token_support import FakeTokenClient, make_runtime

    runtime = make_runtime()
    assert isinstance(runtime.client, FakeTokenClient)
    runtime.client.tokenize_error = ModelGateError("gateway down")
    with pytest.raises(ModelGateError, match="gateway down"):
        await runtime.tokenize_context([HumanMessage(content="问题")])
    with pytest.raises(ModelGateError, match="gateway down"):
        await runtime.tokenize_text("摘要输入")
    assert runtime._cache == {}


async def test_usage_for_runs_batches_over_100_and_validates_response() -> None:
    """批量 Usage 查询按 100 个 run_id 分批、合并响应并校验 runs 结构。"""
    batches: list[list[str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """校验批量查询分批大小并返回各 run_id 的聚合。"""
        assert request.method == "POST" and request.url.path == "/v1/usage/query"
        payload = json.loads(request.content)
        run_ids = payload["run_ids"]
        assert 0 < len(run_ids) <= 100
        batches.append(run_ids)
        return httpx.Response(200, json={
            "runs": {
                run_id: {
                    "model_calls": 1, "pending_calls": 0, "unknown_calls": 0,
                    "input_tokens": 3, "output_tokens": 2, "total_tokens": 5,
                    "cached_tokens": 0, "complete": True, "usage_source": "provider",
                }
                for run_id in run_ids
            },
        })

    client = _client(handler)
    run_ids = [f"run-{index:03d}" for index in range(205)]
    try:
        result = await client.usage_for_runs(run_ids)
        assert [len(batch) for batch in batches] == [100, 100, 5]
        assert list(result) == run_ids
        assert result["run-199"]["total_tokens"] == 5
        assert await client.usage_for_runs([]) == {}
        assert len(batches) == 3
    finally:
        await client.aclose()

    invalid = _client(lambda request: httpx.Response(200, json={"runs": []}))
    try:
        with pytest.raises(ModelGateError, match="runs"):
            await invalid.usage_for_runs(["r1"])
    finally:
        await invalid.aclose()


async def test_removed_token_and_usage_modules_and_persisted_fields() -> None:
    """旧本地 Token 模块、安全比例与非持久化 Usage 字段均不得残留。"""
    import importlib

    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("app.agent.harness.context.tokens")
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("app.agent.runtime.providers")
    from app.core import config as core_config
    from app.models import AgentRun, Message
    from app.schemas.chat import MessageResp

    assert not hasattr(core_config, "CONTEXT_SAFETY_RATIO")
    assert "usage" not in {column.name for column in AgentRun.__table__.columns}
    assert "tokens" not in {column.name for column in Message.__table__.columns}
    assert "tokens" not in MessageResp.model_fields
