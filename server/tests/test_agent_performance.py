"""执行效率与可靠性回归：工具序号归属、重复失败拦截、视觉限流隔离与提示词契约。"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from langchain.agents.middleware.types import ToolCallRequest
from langchain_core.exceptions import ModelRateLimitError
from langchain_core.messages import AIMessage, AIMessageChunk, ToolMessage
from langchain_core.tools import ToolException

from app.chat.agent.tutor import TutorAgent
from app.chat.attachments import pipeline, storage
from app.chat.attachments.vision import get_vision_client
from app.chat.middleware.tool_result import (
    build_tool_error_middleware,
    format_tool_error,
)
from app.chat.model import ReasoningChatOpenAI, _TOOL_INDEX, _ToolIndex
from app.chat.prompt import load_prompt
from app.chat.tools.search import build_web_search
from app.chat.tools import vision as vision_tools
from app.chat.tools.vision import review
from app.chat.workspace import ChatPrincipal
from app.config import VisionSettings, settings
from app.models import Attachment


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


async def test_failed_calls_do_not_block_other_workers() -> None:
    """共享同一工具中间件的 Worker 可以在环境修复后执行相同参数。"""
    middleware = build_tool_error_middleware()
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


@pytest.mark.parametrize("enabled", [True, False])
def test_review_registration_reuses_global_tool_without_loading_client(enabled: bool) -> None:
    """按视觉配置注册同一个全局工具，装配时不加载视觉客户端。"""
    vision_cfg = (
        VisionSettings(base_url="http://127.0.0.1:1/v1", api_key="test", model="test")
        if enabled else VisionSettings()
    )
    cfg = replace(settings, agent=replace(settings.agent, vision=vision_cfg))
    first = TutorAgent(model=build_model(), cfg=cfg)
    second = TutorAgent(model=first.model, cfg=cfg)
    assert first.review_tool is second.review_tool is (review if enabled else None)
    assert get_vision_client.cache_info().currsize == 0


async def test_vision_rate_limit_is_retried_then_reported_as_tool_error(
    fake_vision: type[FakeVisionClient], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """限流在工具内有限重试；重试耗尽后以可恢复的工具错误返回，不终止整轮任务。"""
    vision_cfg = replace(settings.agent.vision, max_retries=2)
    fake_vision.failures = 2
    cfg = replace(settings, agent=replace(settings.agent, vision=vision_cfg))
    monkeypatch.setattr(vision_tools, "settings", cfg)
    assert await review.ainvoke({"image_url": "https://example.com/a.png", "prompt": "检查版式"}) == "版式正常"
    assert fake_vision.calls == 3

    fake_vision.calls = 0
    fake_vision.failures = 99
    monkeypatch.setattr(vision_tools, "settings", replace(
        cfg, agent=replace(cfg.agent, vision=replace(vision_cfg, max_retries=0)),
    ))
    with pytest.raises(ToolException, match="视觉模型暂时不可用"):
        await review.ainvoke({"image_url": "https://example.com/a.png", "prompt": "检查版式"})


async def test_vision_concurrency_is_bounded(
    fake_vision: type[FakeVisionClient], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """附件描述和审核工具共享同一视觉并发闸门。"""
    vision_cfg = replace(settings.agent.vision, max_concurrency=1, max_retries=0)
    cfg = replace(settings, agent=replace(
        settings.agent, vision=vision_cfg,
        llm=replace(settings.agent.llm, input_modalities=("text",)),
    ))
    monkeypatch.setattr(vision_tools, "settings", cfg)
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

    monkeypatch.setattr(fake_vision, "ainvoke", slow)
    monkeypatch.setattr(pipeline, "get_vision_client", get_vision_client)
    principal = ChatPrincipal("u", "c", tmp_path / "chat/u/c", tmp_path / "memory/u")
    path = principal.workspace_dir / "attachments/image.png"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"image")
    attachment = Attachment(
        user_id="u", conversation_id="c", filename="image.png", ext=".png",
        kind=storage.KIND_IMAGE, mime="image/png", sha256="test",
        stored="u/c/attachments/image.png",
    )
    prepared, *_ = await asyncio.gather(
        pipeline._prepare_attachment(
            attachment, principal=principal, question="描述", cfg=cfg, text_budget=4000,
        ),
        *[
        review.ainvoke({"image_url": f"https://example.com/{i}.png", "prompt": "检查"})
        for i in range(3)
        ],
    )
    assert prepared[0].body == "版式正常" and fake_vision.calls == 4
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
    workspace = load_prompt("workspace").body
    assert "调用效率" in tutor and "同一次模型响应" in tutor
    assert "不要连续重试完全相同的调用" in tutor
    assert "只补做缺失部分" in tutor
    assert "调用效率" in worker and "重复回读" in worker
    assert "并行发出" in explorer
    # 不可逆操作确认、完成与停止、技能确认边界不得因压缩提示词而丢失。
    assert "不可逆操作" in tutor and "不为了确认" in tutor
    assert "阻塞错误与核心验收失败必须修复" in workspace and "非阻塞警告或润色修复最多两轮" in workspace
    skills = load_prompt("middleware/skills").body
    assert "不重复确认" in skills and "区分阻断与非阻断" in skills
    # Todo 不再要求每个细粒度步骤单独更新。
    todo = load_prompt("middleware/todo").body
    assert "批量更新" in todo and "完成一次工具调用本身不构成更新理由" in todo
    # 技能按需加载，不阅读内部实现源码。
    assert "渐进加载" in skills and "不搜索或通读技能内部实现" in skills


def test_workspace_prompt_batches_deterministic_steps() -> None:
    """工作区规范要求把有确定顺序的检查与执行合并为一次调用。"""
    workspace = load_prompt("workspace").body
    assert "合并到单条命令" in workspace
    assert "只补做缺失部分" in load_prompt("agents/tutor").body


def test_vision_settings_are_configurable() -> None:
    """视觉并发上限与共享输入预算均可配置且有合法下限。"""
    from app.config import load_settings

    assert load_settings().agent.vision.max_concurrency >= 1
    assert settings.agent.input_budget > 0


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
