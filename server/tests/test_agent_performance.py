"""执行效率与可靠性回归：工具序号归属、重复失败拦截、视觉失败回执与提示词契约。"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from langchain.agents.middleware.types import ToolCallRequest
from langchain_core.exceptions import ModelRateLimitError
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import ToolException

from app.agent.tools.vision import review
from langchain.agents.middleware import ToolErrorMiddleware
from app.agent.execution.errors import format_tool_error
from app.agent.llm import ReasoningChatOpenAI
from app.agent.prompts.loader import build_system_prompt
from app.agent.tools.web_search import web_search
from app.agent.execution.contracts import (
    AgentRunContext,
    ChatPrincipal,
    tool_scope,
)
from app.core.config import VisionSettings, settings


def build_model() -> ReasoningChatOpenAI:
    """构造不发起网络请求的兼容客户端，仅用于装配测试。"""
    return ReasoningChatOpenAI(
        model="unit-test", api_key="unit-test", base_url="http://127.0.0.1:1/v1",
        max_retries=0, reasoning_mode="off",
    )


def request(name: str, args: dict[str, Any] | None = None, call_id: str = "call") -> ToolCallRequest:
    """构造只带工具名称与参数的最小工具请求。"""
    return ToolCallRequest(
        tool_call={"name": name, "args": args or {}, "id": call_id},
        tool=None, state={}, runtime=None,
    )


async def test_failed_calls_do_not_block_other_workers() -> None:
    """共享同一工具中间件的 Worker 可以在环境修复后执行相同参数。"""
    middleware = ToolErrorMiddleware(on_error=format_tool_error)
    target = request("execute", {"command": "python build.py"})

    async def failing(_request: ToolCallRequest) -> ToolMessage:
        """模拟依赖暂未准备好。"""
        raise ToolException("依赖缺失")

    async def recovered(req: ToolCallRequest) -> ToolMessage:
        """确认同参数的新调用能够真正执行。"""
        return ToolMessage(content="完成", tool_call_id=req.tool_call["id"])

    results = await asyncio.gather(*(middleware.awrap_tool_call(target, failing) for _ in range(2)))
    assert all(item.status == "error" for item in results)
    assert (await middleware.awrap_tool_call(target, recovered)).content == "完成"


class FakeVisionClient:
    """按顺序返回失败或结论的视觉客户端替身。"""

    calls = 0
    failures = 0
    options: dict[str, Any] = {}

    def __init__(self, **_kwargs: Any) -> None:
        """记录全局配置传给 SDK 的参数。"""
        type(self).options = _kwargs

    async def aclose_owned_transport(self) -> None:
        """模拟关闭 SDK 自有连接池。"""

    async def ainvoke(self, _messages: Any, **_kwargs: Any) -> AIMessage:
        """前 failures 次抛出限流异常，之后返回检查结论。"""
        type(self).calls += 1
        if type(self).calls <= type(self).failures:
            raise ModelRateLimitError("HTTP 429 限流")
        return AIMessage(content="版式正常")


@pytest.fixture()
def fake_vision(monkeypatch: pytest.MonkeyPatch) -> type[FakeVisionClient]:
    """替换真实视觉客户端，避免测试访问外部接口。"""

    FakeVisionClient.calls = 0
    FakeVisionClient.failures = 0
    monkeypatch.setattr("app.agent.llm.ReasoningChatOpenAI", FakeVisionClient)
    return FakeVisionClient


@pytest.fixture()
def run_ctx(tmp_path: Path) -> AgentRunContext:
    """提供带独立并发闸门的最小运行上下文，供工具直调与上下文派生测试使用。"""
    return AgentRunContext(
        principal=ChatPrincipal("u", "c", tmp_path, tmp_path / "memory"),
        cfg=settings,
    )


def test_run_context_replace_reuses_concurrency_gates(run_ctx: AgentRunContext) -> None:
    """派生运行上下文必须复用同一信号量，不能重置每轮 5 并发额度。"""
    derived = replace(run_ctx, runtime=None)
    assert derived.search_slots is run_ctx.search_slots
    assert derived.review_slots is run_ctx.review_slots


@pytest.mark.parametrize("configured_model", ["test/model", ""])
def test_review_registration_binds_workspace_without_loading_client(
    tmp_path: Path,
    configured_model: str,
) -> None:
    """系统装配直接挂载 review 工具且构图不会加载图片分析客户端。"""
    from app.agent.execution.contracts import AgentRunContext, ChatPrincipal
    from app.agent.roles.tutor import build_tutor_agent
    from tests.token_support import make_runtime
    vision_cfg = VisionSettings(model=configured_model)
    cfg = replace(settings, agent=replace(settings.agent, vision=vision_cfg))
    local_cfg = replace(cfg, skills_dir=tmp_path / "skills")
    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    runtime = make_runtime(model="test/model")
    graphs = [
        build_tutor_agent(build_model(), AgentRunContext(principal, local_cfg, runtime=runtime))
        for _ in range(2)
    ]
    for graph in graphs:
        tools = graph.nodes["tools"].bound.tools_by_name
        assert "review" in tools
        assert set(tools["review"].args) == {"url", "prompt"}


async def test_vision_retry_budget_comes_from_llm_and_failure_is_tool_error(
    tmp_path: Path,
    fake_vision: type[FakeVisionClient], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """视觉重试次数只读取当前用户运行时的 max_retries，工具不叠加重试并以工具错误报告失败。"""
    from tests.token_support import make_runtime

    runtime = make_runtime(model="test/model", api_key="test-only")
    run_ctx = AgentRunContext(
        principal=ChatPrincipal("u", "c", tmp_path, tmp_path / "memory"),
        cfg=replace(settings, skills_dir=tmp_path / "skills", agent=replace(
            settings.agent, vision=replace(settings.agent.vision, model="test/model"),
        )),
        runtime=runtime,
    )
    fake_vision.failures = 99
    with pytest.raises(ToolException, match="图片分析失败") as raised:
        with tool_scope("tutor", run_ctx):
            await review.ainvoke({"url": "https://example.test/image.png", "prompt": "检查版式"})
    assert fake_vision.calls == 1
    assert fake_vision.options["max_retries"] == settings.model_gate.max_retries
    assert isinstance(raised.value.__cause__, ModelRateLimitError)


async def test_review_uses_current_vision_model_or_falls_back_from_text_model(
    tmp_path: Path,
    fake_vision: type[FakeVisionClient],
) -> None:
    """多模态模型可直接调用 review；文本模型留空覆盖时回退目录首个视觉模型。"""
    from tests.token_support import make_capabilities
    from app.agent.llm import ModelRuntime

    catalog = {
        "a-text": make_capabilities(vision=False),
        "b-vision": make_capabilities(vision=True),
        "c-vision": make_capabilities(vision=True),
    }
    text_ctx = AgentRunContext(
        principal=ChatPrincipal("u", "c", tmp_path, tmp_path / "memory"),
        cfg=replace(settings, skills_dir=tmp_path / "skills", agent=replace(
            settings.agent, vision=replace(settings.agent.vision, model=""),
        )),
        runtime=ModelRuntime(model="a-text", api_key="test-only", catalog=catalog),
    )
    with tool_scope("tutor", text_ctx):
        assert await review.ainvoke({"url": "https://example.test/image.png", "prompt": "看图"}) == "版式正常"
    assert fake_vision.options["model"] == "b-vision"

    vision_ctx = replace(
        text_ctx,
        runtime=ModelRuntime(model="c-vision", api_key="test-only", catalog=catalog),
    )
    with tool_scope("tutor", vision_ctx):
        assert await review.ainvoke({"url": "https://example.test/image.png", "prompt": "复查"}) == "版式正常"
    assert fake_vision.options["model"] == "c-vision"


def test_web_search_only_exposes_query_argument() -> None:
    """联网检索只向模型暴露 query 参数，避免供应商完整 Schema 占用每次请求预算。"""
    assert web_search.name == "web_search"
    assert set(web_search.args) == {"query"}


async def test_search_uses_global_settings_and_reuses_client(
    run_ctx: AgentRunContext, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """全局配置决定检索参数及结果上限，重复取客户端不重新创建连接。"""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    import app.agent.tools.web_search as search

    invoke = AsyncMock(return_value={"answer": " 全局 摘要 ", "results": [
        {"title": "首条", "url": "https://example.com/first", "content": "文" * 500},
        {"title": "超额条目", "url": "https://example.com/second", "content": "忽略"},
    ]})
    constructor = Mock(return_value=SimpleNamespace(ainvoke=invoke))
    monkeypatch.setattr(search, "TavilySearch", constructor)
    monkeypatch.setattr(search, "settings", replace(
        settings, search=replace(settings.search, api_key="test-global", max_results=1),
    ))
    constructor.assert_not_called()
    assert search.get_search_client() is search.get_search_client()
    constructor.assert_called_once_with(
        name="web_search", max_results=1, tavily_api_key="test-global", handle_tool_error=False,
    )
    with tool_scope("tutor", run_ctx):
        result = await web_search.ainvoke({"query": "测试全局配置"})
    invoke.assert_awaited_once_with({"query": "测试全局配置"})
    assert "摘要：全局 摘要" in result and "https://example.com/first" in result
    assert result.count("文") == 400 and "超额条目" not in result


@pytest.mark.parametrize("error", ["upstream unavailable", {"message": "unavailable"}])
async def test_search_structured_error_does_not_raise_type_error(
    run_ctx: AgentRunContext, monkeypatch: pytest.MonkeyPatch, error: Any,
) -> None:
    """搜索 SDK 返回字符串或对象错误时保持可恢复工具异常。"""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    import app.agent.tools.web_search as search

    loader = Mock(return_value=SimpleNamespace(ainvoke=AsyncMock(return_value={"error": error})))
    monkeypatch.setattr(search, "get_search_client", loader)
    with tool_scope("tutor", run_ctx):
        with pytest.raises(ToolException, match="联网搜索服务调用失败"):
            await web_search.ainvoke({"query": "测试"})
    loader.assert_called_once_with()


def test_prompts_require_batched_operations_and_no_repeated_work() -> None:
    """三个智能体的提示词都要求并行独立调用、以质量验收，并禁止重复验证已完成的工作。"""
    tutor = build_system_prompt(settings, role="tutor").body
    worker = build_system_prompt(settings, role="worker").body
    explorer = build_system_prompt(settings, role="explorer").body
    assert "调用效率" in tutor and "同一次模型响应" in tutor
    assert "不要连续重试完全相同的调用" in tutor
    assert "复用已有文件和验证结果" in tutor
    assert "不设固定检索次数上限" in tutor and "单轮最多同时 5 个" in tutor
    assert "最多同时调用 5 个子智能体" in tutor and "等待前一批回执后再发出下一批" in tutor
    assert "最多同时调用 5 个子智能体" not in worker and "最多同时调用 5 个子智能体" not in explorer
    assert "调用效率" in worker and "重复回读" in worker
    assert "并行发出" in explorer and "不设固定检索次数上限" in explorer
    assert "确定性检查" in tutor and "不设总次数" in tutor
    # 不可逆操作确认、完成与停止、技能确认边界不得因压缩提示词而丢失。
    assert "不可逆操作" in tutor and "不为了确认" in tutor
    assert "阻塞错误与核心验收失败必须修复" in tutor
    assert "修复阻断问题后再交付" in tutor
    assert "不因可选配色、审美建议无限重渲染打磨" in tutor
    assert "不重复确认" in tutor and "区分阻断与非阻断" in tutor
    assert "生成构造器" in tutor and "不设总次数" in tutor
    # Todo 不再要求每个细粒度步骤单独更新。
    assert "批量更新" in tutor and "完成一次工具调用本身不构成更新理由" in tutor
    assert "交付契约" in tutor
    # 技能按需加载，不阅读内部实现源码。
    assert "渐进加载" in tutor and "不搜索或通读技能内部实现" in tutor


def test_workspace_prompt_batches_deterministic_steps() -> None:
    """工作区规范要求把有确定顺序的检查与执行合并为一次调用。"""
    for role in ("tutor", "worker"):
        body = build_system_prompt(settings, role=role).body
        assert "合并执行" in body
        assert "只补做未完成部分" in body
    assert "只补做未完成部分" in build_system_prompt(settings, role="explorer").body


def test_generic_api_error_inside_subtask_is_recoverable() -> None:
    """子智能体的通用 API 失败只在 task 边界降级，不作废整轮任务。"""
    from langchain_core.exceptions import ModelAPIError

    converted = format_tool_error(ModelAPIError("上游 500"), request("task"))
    assert converted is not None and "子任务执行失败" in converted


async def test_tool_node_runs_batched_calls_concurrently() -> None:
    """同一条消息中的多个独立工具调用必须并发执行，而不是逐个等待。"""
    from langchain_core.tools import tool
    from langgraph.graph import MessagesState, StateGraph
    from langgraph.prebuilt.tool_node import ToolNode

    started = 0
    both_started = asyncio.Event()

    @tool
    async def wait_for_peer(label: str) -> str:
        """等待同批另一个调用启动，以证明 ToolNode 未串行执行。"""
        nonlocal started
        started += 1
        if started == 2:
            both_started.set()
        await asyncio.wait_for(both_started.wait(), timeout=2)
        return label

    calls = [
        {"name": "wait_for_peer", "args": {"label": label}, "id": f"call-{label}", "type": "tool_call"}
        for label in ("a", "b")
    ]
    # ToolNode 需要图运行时注入内部状态；通过最小 StateGraph 走与生产一致的执行路径。
    builder = StateGraph(MessagesState)
    builder.add_node("tools", ToolNode([wait_for_peer]))
    builder.set_entry_point("tools")
    result = await builder.compile().ainvoke({
        "messages": [AIMessage(content="", tool_calls=calls)],
    })
    assert started == 2
    tool_messages = {
        message.content for message in result["messages"] if isinstance(message, ToolMessage)
    }
    assert tool_messages == {"a", "b"}


async def test_search_tool_concurrency_is_capped_at_five_without_total_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """web_search 等搜索/抓取工具共享每轮 5 并发闸门，连续调用不设总次数上限，失败会释放许可。"""
    import app.agent.tools.web_search as search_mod

    class SlowSearchClient:
        """记录并发峰值并模拟一个失败的查询。"""

        active = 0
        peak = 0
        calls = 0

        async def ainvoke(self, args: dict[str, str]) -> dict[str, Any]:
            type(self).calls += 1
            type(self).active += 1
            type(self).peak = max(type(self).peak, type(self).active)
            try:
                await asyncio.sleep(0.02)
                if args["query"] == "会失败":
                    raise RuntimeError("模拟供应商失败")
                return {"answer": "完成", "results": []}
            finally:
                type(self).active -= 1

    client = SlowSearchClient()
    monkeypatch.setattr(search_mod, "get_search_client", lambda: client)
    run_ctx = AgentRunContext(
        principal=ChatPrincipal("u", "c", tmp_path, tmp_path / "memory"),
        cfg=replace(settings, skills_dir=tmp_path / "skills"),
    )

    async def invoke(index: int) -> str:
        role = ("tutor", "worker", "explorer")[index % 3]
        with tool_scope(role, run_ctx):
            return await web_search.ainvoke({"query": "会失败" if index == 4 else f"查询 {index}"})

    results = await asyncio.gather(*(invoke(index) for index in range(12)), return_exceptions=True)
    assert sum(isinstance(result, str) for result in results) == 11
    assert isinstance(results[4], RuntimeError)
    assert SlowSearchClient.peak == 5
    assert SlowSearchClient.calls == 12

    # 失败调用释放许可后，同一个运行上下文仍可继续调用任意多次，没有总次数/额度拒绝。
    with tool_scope("tutor", run_ctx):
        assert "完成" in await web_search.ainvoke({"query": "后续查询"})
    assert SlowSearchClient.calls == 13


async def test_search_and_fetch_tools_share_one_concurrency_gate(
    run_ctx: AgentRunContext, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """search_knowledge、web_search、webfetch 在同一运行上下文中共享每轮 5 并发闸门。"""
    import threading
    import time
    import app.agent.tools.knowledge_search as kb_mod
    import app.agent.tools.web_fetch as fetch_mod
    import app.agent.tools.web_search as search_mod
    from app.agent.tools.knowledge_search import search_knowledge
    from app.agent.tools.web_fetch import webfetch

    lock = threading.Lock()
    state = {"active": 0, "peak": 0, "calls": 0}

    def enter() -> None:
        with lock:
            state["active"] += 1
            state["calls"] += 1
            state["peak"] = max(state["peak"], state["active"])

    def leave() -> None:
        with lock:
            state["active"] -= 1

    def fake_search(*_args: Any, **_kwargs: Any) -> list[dict[str, str]]:
        enter()
        try:
            time.sleep(0.02)
        finally:
            leave()
        return []

    class SlowSearchClient:
        async def ainvoke(self, _args: dict[str, str]) -> dict[str, Any]:
            enter()
            try:
                await asyncio.sleep(0.02)
            finally:
                leave()
            return {"answer": "完成", "results": []}

    class FakeResponse:
        content_type = "text/plain"
        charset = "utf-8"
        url = "https://example.test/page"

        async def __aenter__(self) -> "FakeResponse":
            enter()
            return self

        async def __aexit__(self, *_args: Any) -> bool:
            leave()
            return False

        def raise_for_status(self) -> None:
            """模拟 HTTP 状态正常。"""

        @property
        def content(self) -> "FakeResponse":
            return self

        async def iter_chunked(self, _size: int) -> Any:
            """返回一次网页内容块并保持异步迭代协议。"""
            await asyncio.sleep(0.02)
            yield b"ok"

    class FakeSession:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> "FakeSession":
            return self

        async def __aexit__(self, *_args: Any) -> bool:
            return False

        def get(self, _url: str, **_kwargs: Any) -> FakeResponse:
            return FakeResponse()

    monkeypatch.setattr(kb_mod.store, "search", fake_search)
    monkeypatch.setattr(search_mod, "get_search_client", lambda: SlowSearchClient())
    monkeypatch.setattr(fetch_mod.aiohttp, "ClientSession", FakeSession)

    async def invoke(index: int) -> Any:
        role = ("tutor", "worker", "explorer")[index % 3]
        with tool_scope(role, run_ctx):
            if index % 3 == 0:
                return await search_knowledge.ainvoke({"query": f"查询 {index}", "scope": "public"})
            if index % 3 == 1:
                return await web_search.ainvoke({"query": f"查询 {index}"})
            return await webfetch.ainvoke({"url": f"https://example.test/{index}"})

    results = await asyncio.gather(*(invoke(index) for index in range(12)))
    assert len(results) == 12
    assert state["calls"] == 12
    assert state["peak"] == 5


async def test_review_concurrency_is_capped_at_five_without_total_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """review 最多同时 5 个在途调用，不设总次数上限，也不复用或拒绝后续调用。"""
    class ActiveVisionClient:
        """模拟视觉模型并记录在所有角色共享下的并发峰值。"""

        active = 0
        peak = 0
        calls = 0

        def __init__(self, **_kwargs: Any) -> None:
            pass

        async def ainvoke(self, _messages: Any, **_kwargs: Any) -> AIMessage:
            type(self).calls += 1
            type(self).active += 1
            type(self).peak = max(type(self).peak, type(self).active)
            try:
                await asyncio.sleep(0.02)
                return AIMessage(content=f"视觉结果 {type(self).calls}")
            finally:
                type(self).active -= 1

        async def aclose_owned_transport(self) -> None:
            """模拟关闭独立视觉客户端连接池。"""

    monkeypatch.setattr("app.agent.llm.ReasoningChatOpenAI", ActiveVisionClient)
    from tests.token_support import make_runtime

    runtime = make_runtime(model="test/model")
    cfg = replace(
        settings,
        skills_dir=tmp_path / "skills",
        agent=replace(
            settings.agent,
            vision=replace(settings.agent.vision, model="test/model"),
        ),
    )
    run_ctx = AgentRunContext(
        principal=ChatPrincipal("u", "c", tmp_path, tmp_path / "memory"),
        cfg=cfg,
        runtime=runtime,
    )

    async def invoke(index: int) -> str:
        role = ("tutor", "worker", "explorer")[index % 3]
        with tool_scope(role, run_ctx):
            return await review.ainvoke({
                "url": f"https://example.test/{index}.png",
                "prompt": f"检查清晰度 {index}",
            })

    results = await asyncio.gather(*(invoke(index) for index in range(12)))
    assert len(results) == 12
    assert ActiveVisionClient.peak == 5
    assert ActiveVisionClient.calls == 12
    # 额外的顺序调用仍被允许，证明只有并发上限而没有总次数限制。
    with tool_scope("tutor", run_ctx):
        assert await review.ainvoke({
            "url": "https://example.test/after.png",
            "prompt": "复查",
        })
    assert ActiveVisionClient.calls == 13
