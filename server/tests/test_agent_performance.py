"""执行效率与可靠性回归：工具序号归属、重复失败拦截、视觉限流隔离与提示词契约。"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any

import pytest
from langchain.agents.middleware.types import ToolCallRequest
from langchain_core.exceptions import ModelRateLimitError
from langchain_core.messages import AIMessage, AIMessageChunk, ToolMessage
from langchain_core.tools import ToolException

from app.chat.middleware.tool_result import (
    REPEAT_FAILURE_LIMIT,
    ToolResultMiddleware,
    format_tool_error,
)
from app.chat.model import ReasoningChatOpenAI, _TOOL_INDEX, _ToolIndex
from app.chat.prompt import load_prompt
from app.chat.tools.search import build_web_search
from app.chat.tools.vision import build_vision_review
from app.config import settings


def tool_chunk(index: int | None, *, call_id: str | None = None, args: str = "") -> dict[str, Any]:
    """构造一个供应商风格的流式分片。

    Args:
        index: 工具调用序号，None 表示供应商未给出序号。
        call_id: 首次出现的调用标识。
        args: 本次分片携带的参数片段。

    Returns:
        可直接交给模型适配器解析的原始分片字典。
    """
    call: dict[str, Any] = {"index": index, "function": {"arguments": args}}
    if call_id is not None:
        call["id"] = call_id
        call["type"] = "function"
        call["function"]["name"] = "write_file"
    return {"choices": [{"index": 0, "delta": {"tool_calls": [call]}, "finish_reason": None}]}


def build_model() -> ReasoningChatOpenAI:
    """构造不发起网络请求的兼容客户端，仅用于分片解析。"""
    return ReasoningChatOpenAI(
        model="unit-test", api_key="unit-test", base_url="http://127.0.0.1:1/v1", max_retries=0,
    )


def test_missing_index_fragment_is_attributed_by_call_id() -> None:
    """多个并行调用时，缺少 index 的分片按调用 id 归属到正确的工具调用。"""
    model = build_model()
    state = _ToolIndex()
    token = _TOOL_INDEX.set(state)
    try:
        model._convert_chunk_to_generation_chunk(tool_chunk(0, call_id="a", args='{"x"'), AIMessageChunk, None)
        model._convert_chunk_to_generation_chunk(tool_chunk(1, call_id="b", args='{"y"'), AIMessageChunk, None)
        chunk = model._convert_chunk_to_generation_chunk(
            tool_chunk(None, call_id="b", args='":1}'), AIMessageChunk, None,
        )
    finally:
        _TOOL_INDEX.reset(token)
    assert chunk is not None
    assert chunk.message.tool_call_chunks[0]["index"] == 1
    assert not state.ambiguous


def test_fragment_without_index_or_id_marks_ambiguity() -> None:
    """多个在途调用且分片既无 index 也无 id 时标记协议歧义，不做猜测。"""
    model = build_model()
    state = _ToolIndex(open=1, by_id={"a": 0, "b": 1})
    token = _TOOL_INDEX.set(state)
    try:
        model._convert_chunk_to_generation_chunk(tool_chunk(None, args='}'), AIMessageChunk, None)
    finally:
        _TOOL_INDEX.reset(token)
    assert state.ambiguous


def request(name: str, args: dict[str, Any] | None = None, call_id: str = "call") -> ToolCallRequest:
    """构造只带工具名称与参数的最小工具请求。"""
    return ToolCallRequest(
        tool_call={"name": name, "args": args or {}, "id": call_id},
        tool=None, state={}, runtime=None,
    )


async def test_repeated_identical_failure_stops_reexecution() -> None:
    """完全相同的调用连续失败达到上限后不再执行，避免无效重试消耗模型调用。"""
    middleware = ToolResultMiddleware()
    executions = 0

    async def failing(_request: ToolCallRequest) -> ToolMessage:
        """模拟稳定失败的工具。"""
        nonlocal executions
        executions += 1
        raise ToolException("依赖缺失")

    target = request("execute", {"command": "python build.py"})
    for _ in range(REPEAT_FAILURE_LIMIT):
        result = await middleware.awrap_tool_call(target, failing)
        assert isinstance(result, ToolMessage) and result.status == "error"
    blocked = await middleware.awrap_tool_call(target, failing)
    assert isinstance(blocked, ToolMessage) and blocked.status == "error"
    assert "相同的参数已连续失败" in blocked.content
    # 第三次没有真正执行工具，失败回执仍然配对到同一个调用。
    assert executions == REPEAT_FAILURE_LIMIT
    assert blocked.tool_call_id == "call"

    # 参数不同的调用不受影响：仍然真实执行，并以可恢复错误回执返回。
    other = request("execute", {"command": "python build.py --check"}, call_id="other")
    recovered = await middleware.awrap_tool_call(other, failing)
    assert isinstance(recovered, ToolMessage) and recovered.status == "error"
    assert executions == REPEAT_FAILURE_LIMIT + 1


class FakeVisionClient:
    """按顺序返回失败或结论的视觉客户端替身。"""

    calls = 0
    failures = 0

    def __init__(self, **_kwargs: Any) -> None:
        """忽略真实客户端参数。"""

    async def ainvoke(self, _messages: Any, **_kwargs: Any) -> AIMessage:
        """前 failures 次抛出限流异常，之后返回检查结论。"""
        type(self).calls += 1
        if type(self).calls <= type(self).failures:
            raise ModelRateLimitError("HTTP 429 限流")
        return AIMessage(content="版式正常")


@pytest.fixture()
def fake_vision(monkeypatch: pytest.MonkeyPatch) -> type[FakeVisionClient]:
    """替换真实视觉客户端，避免测试访问外部接口。"""
    import langchain_openai

    FakeVisionClient.calls = 0
    FakeVisionClient.failures = 0
    monkeypatch.setattr(langchain_openai, "ChatOpenAI", FakeVisionClient)
    return FakeVisionClient


async def test_vision_rate_limit_is_retried_then_reported_as_tool_error(
    fake_vision: type[FakeVisionClient],
) -> None:
    """限流在工具内有限重试；重试耗尽后以可恢复的工具错误返回，不终止整轮任务。"""
    cfg = replace(settings, agent=replace(settings.agent, vision=replace(settings.agent.vision, max_retries=2)))
    fake_vision.failures = 2
    review = build_vision_review(cfg)
    assert review is not None
    assert await review.ainvoke({"image_url": "https://example.com/a.png", "prompt": "检查版式"}) == "版式正常"
    assert fake_vision.calls == 3

    fake_vision.calls = 0
    fake_vision.failures = 99
    exhausted = build_vision_review(replace(cfg, agent=replace(cfg.agent, vision=replace(cfg.agent.vision, max_retries=0))))
    assert exhausted is not None
    with pytest.raises(ToolException, match="视觉模型暂时不可用"):
        await exhausted.ainvoke({"image_url": "https://example.com/a.png", "prompt": "检查版式"})


async def test_vision_concurrency_is_bounded(fake_vision: type[FakeVisionClient]) -> None:
    """多个并发审核请求受独立并发上限约束，不无限压满视觉接口。"""
    cfg = replace(settings, agent=replace(
        settings.agent,
        vision=replace(settings.agent.vision, max_concurrency=1, max_retries=0),
    ))
    review = build_vision_review(cfg)
    assert review is not None
    running = 0
    peak = 0
    original = fake_vision.ainvoke

    async def slow(self: FakeVisionClient, messages: Any, **kwargs: Any) -> AIMessage:
        """记录同时在途的请求数。"""
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.02)
        running -= 1
        return await original(self, messages, **kwargs)

    fake_vision.ainvoke = slow  # type: ignore[method-assign]
    await asyncio.gather(*[
        review.ainvoke({"image_url": f"https://example.com/{i}.png", "prompt": "检查"})
        for i in range(4)
    ])
    assert peak == 1


def test_web_search_only_exposes_query_argument() -> None:
    """联网检索只向模型暴露 query 参数，避免供应商完整 Schema 占用每次请求预算。"""
    tool = build_web_search(settings)
    assert tool is not None and tool.name == "web_search"
    assert set(tool.args) == {"query"}


def test_prompts_require_batched_operations_and_no_repeated_work() -> None:
    """三个智能体的提示词都要求合并确定性操作，并禁止重复验证已完成的工作。"""
    tutor = load_prompt("agents/tutor").body
    worker = load_prompt("agents/worker").body
    explorer = load_prompt("agents/explorer").body
    assert "调用效率" in tutor and "同一次模型响应" in tutor
    assert "不要连续重试完全相同的调用" in tutor
    assert "只补做缺失部分" in tutor
    assert "调用效率" in worker and "重复回读" in worker
    assert "并行发出" in explorer
    # Todo 不再要求每个细粒度步骤单独更新。
    todo = load_prompt("middleware/todo").body
    assert "批量更新" in todo and "完成一次工具调用本身不构成更新理由" in todo
    # 技能按需加载，不阅读内部实现源码。
    skills = load_prompt("middleware/skills").body
    assert "渐进加载" in skills and "不搜索或通读技能内部实现" in skills


def test_workspace_prompt_batches_deterministic_steps() -> None:
    """工作区规范要求把有确定顺序的检查与执行合并为一次调用。"""
    workspace = load_prompt("workspace").body
    assert "合并到一条命令或一段脚本" in workspace
    assert "已有产物经确认可用时不重新生成" in workspace


def test_vision_settings_are_configurable() -> None:
    """视觉并发上限可配置且有合法下限。"""
    from app.config import load_settings

    assert load_settings().agent.vision.max_concurrency >= 1
    assert settings.agent.context.working_tokens > 0


def test_tool_history_edit_keeps_arguments_instead_of_empty_object() -> None:
    """历史工具清理保留键名与路径，避免模型模仿空参数并丢失文件位置。"""
    from app.chat.middleware.context import ToolHistoryEdit

    edit = ToolHistoryEdit(trigger=1, keep=0, clear_tool_inputs=True)
    call = {
        "name": "write_file",
        "args": {"file_path": "output/report.pptx", "content": "x" * 5000},
        "id": "call-1",
        "type": "tool_call",
    }
    messages: list[Any] = [
        AIMessage(content="", tool_calls=[call]),
        ToolMessage(content="Write successful", name="write_file", tool_call_id="call-1"),
    ]
    edit.apply(messages, count_tokens=lambda _messages: 10_000)
    cleared_call = messages[0].tool_calls[0]
    assert cleared_call["args"]["file_path"] == "output/report.pptx"
    # 大段正文被压缩，但参数结构与键名保持可辨识。
    assert len(cleared_call["args"]["content"]) < 400
    assert messages[1].content == "[cleared]"


def test_generic_api_error_inside_subtask_is_recoverable() -> None:
    """子智能体的通用 API 失败只在 task 边界降级，不作废整轮任务。"""
    from langchain_core.exceptions import ModelAPIError

    converted = format_tool_error(ModelAPIError("上游 500"), request("task"))
    assert converted is not None and "子任务执行失败" in converted
