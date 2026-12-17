"""执行效率与可靠性回归：工具序号归属、重复失败拦截、视觉限流隔离与提示词契约。"""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from langchain_core.tools import BaseTool
from langchain.agents.middleware.types import ToolCallRequest
from langchain_core.exceptions import ModelRateLimitError
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import ToolException

from app.services import inputs as pipeline
from app.storage import files as storage
from app.agent.tools.vision import get_vision_client
from langchain.agents.middleware import ToolErrorMiddleware
from app.agent.runtime.errors import format_tool_error
from app.agent.runtime.model import ReasoningChatOpenAI
from app.agent.prompts.loader import load_prompt
from app.agent.tools.search import web_search
from app.agent.runtime.contracts import ChatPrincipal
from app.core.config import VisionSettings, settings
from app.models import Attachment


def build_model() -> ReasoningChatOpenAI:
    """构造不发起网络请求的兼容客户端，仅用于装配测试。"""
    return ReasoningChatOpenAI(
        model="unit-test", api_key="unit-test", base_url="http://127.0.0.1:1/v1", max_retries=0,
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
    monkeypatch.setattr("app.agent.runtime.model.ReasoningChatOpenAI", FakeVisionClient)
    return FakeVisionClient


@pytest.mark.parametrize("enabled", [True, False])
def test_review_registration_binds_workspace_without_loading_client(
    tmp_path: Path, enabled: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """系统装配按运行配置注册会话视觉工具，构图不会加载客户端。"""
    from app.agent.runtime.contracts import AgentRunContext, ChatPrincipal
    from app.agent.roles.tutor import build_tutor_agent
    vision_cfg = VisionSettings(model="test") if enabled else VisionSettings()
    cfg = replace(settings, agent=replace(settings.agent, vision=vision_cfg))
    local_cfg = replace(cfg, skills_dir=tmp_path / "skills")
    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    graphs = [build_tutor_agent(build_model(), AgentRunContext(principal, local_cfg)) for _ in range(2)]
    for graph in graphs:
        tools = graph.nodes["tools"].bound.tools_by_name
        assert ("review" in tools) == enabled
        if enabled:
            assert set(tools["review"].args) == {"image_url", "prompt"}
    assert get_vision_client.cache_info().currsize == 0


async def test_vision_retry_budget_comes_from_llm_and_failure_is_tool_error(
    review: BaseTool,
    fake_vision: type[FakeVisionClient], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """视觉重试次数只读取 llm.max_retries，工具不叠加重试并以工具错误报告失败。"""
    cfg = replace(
        settings,
        agent=replace(
            settings.agent,
            llm=replace(settings.agent.llm, max_retries=2),
        ),
    )
    monkeypatch.setattr("app.agent.tools.vision.settings", cfg)
    fake_vision.failures = 99
    with pytest.raises(ToolException, match="视觉模型暂时不可用") as raised:
        await review.ainvoke({"image_url": "https://example.test/image.png", "prompt": "检查版式"})
    assert fake_vision.calls == 1
    assert fake_vision.options["retry_limit"] == 2
    assert isinstance(raised.value.__cause__, ModelRateLimitError)


@pytest.mark.parametrize("concurrency", [1, 3])
async def test_vision_concurrency_is_bounded(
    review: BaseTool,
    fake_vision: type[FakeVisionClient], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    concurrency: int,
) -> None:
    """附件准备不调用视觉模型，并发图片分析遵守配置的闸门。"""
    vision_cfg = replace(settings.agent.vision, max_concurrency=concurrency)
    cfg = replace(settings, agent=replace(
        settings.agent, vision=vision_cfg,
    ))
    monkeypatch.setattr("app.agent.tools.vision.settings", cfg)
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
    principal = ChatPrincipal("u", "c", tmp_path / "chat/u/c", tmp_path / "memory/u")
    path = principal.workspace_dir / "attachments/image.png"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"image")
    attachment = Attachment(
        conversation_id="c", filename="image.png", ext=".png",
        kind=storage.KIND_IMAGE, mime="image/png", sha256=hashlib.sha256(b"image").hexdigest(),
        stored="attachments/image.png",
    )
    prepared, *_ = await asyncio.gather(
        pipeline.build_user_message(
            [{"type": "image", "attachment_id": attachment.id}], attachments={attachment.id: attachment},
            workspace_dir=principal.workspace_dir, text_budget=4000,
        ),
        *[
            review.ainvoke({"image_url": f"https://example.com/{i}.png", "prompt": "检查"})
            for i in range(6)
        ],
    )
    image_blocks = [block for block in prepared.content if isinstance(block, dict) and block.get("type") == "image"]
    assert image_blocks and image_blocks[0].get("deepagents_blob") and fake_vision.calls == 6
    assert peak == concurrency


def test_web_search_only_exposes_query_argument() -> None:
    """联网检索只向模型暴露 query 参数，避免供应商完整 Schema 占用每次请求预算。"""
    assert web_search.name == "web_search"
    assert set(web_search.args) == {"query"}


async def test_search_uses_global_settings_and_reuses_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """全局配置决定检索参数及结果上限，重复取客户端不重新创建连接。"""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    from app.agent.tools import search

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
    result = await web_search.ainvoke({"query": "测试全局配置"})
    invoke.assert_awaited_once_with({"query": "测试全局配置"})
    assert "摘要：全局 摘要" in result and "https://example.com/first" in result
    assert result.count("文") == 400 and "超额条目" not in result


@pytest.mark.parametrize("error", ["upstream unavailable", {"message": "unavailable"}])
async def test_search_structured_error_does_not_raise_type_error(
    monkeypatch: pytest.MonkeyPatch, error: Any,
) -> None:
    """搜索 SDK 返回字符串或对象错误时保持可恢复工具异常。"""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    from app.agent.tools import search

    loader = Mock(return_value=SimpleNamespace(ainvoke=AsyncMock(return_value={"error": error})))
    monkeypatch.setattr(search, "get_search_client", loader)
    with pytest.raises(ToolException, match="联网搜索服务调用失败"):
        await web_search.ainvoke({"query": "测试"})
    loader.assert_called_once_with()


def test_prompts_require_batched_operations_and_no_repeated_work() -> None:
    """三个智能体的提示词都要求合并确定性操作，并禁止重复验证已完成的工作。"""
    tutor = load_prompt("agents/tutor").body
    worker = load_prompt("agents/worker").body
    explorer = load_prompt("agents/explorer").body
    workspace = load_prompt("workspace").body
    assert "调用效率" in tutor and "同一次模型响应" in tutor
    assert "不要连续重试完全相同的调用" in tutor
    assert "复用已有文件和验证结果" in tutor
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
    assert "合并执行" in load_prompt("local_shell").body
    assert "只补做未完成部分" in load_prompt("workspace").body


def test_vision_settings_are_configurable() -> None:
    """视觉并发上限与共享输入预算均可配置且有合法下限。"""
    from app.core.config import load_settings

    assert load_settings().agent.vision.max_concurrency >= 1
    from app.agent.runtime.model_gate import get_default_model_runtime

    assert get_default_model_runtime().input_budget > 0


async def test_tool_history_edit_keeps_arguments_instead_of_empty_object() -> None:
    """历史工具清理保留键名与路径，避免模型模仿空参数并丢失文件位置。"""
    from app.agent.harness.middleware.context import ToolHistoryMiddleware

    edit = ToolHistoryMiddleware(trigger=1, keep=0)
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
    from langchain.agents.middleware.types import ModelRequest, ModelResponse
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel

    async def capture(request: ModelRequest) -> ModelResponse:
        """保留实际下游请求用于验证裁剪结果。"""
        messages[:] = request.messages
        return ModelResponse(result=[])

    await edit.awrap_model_call(
        ModelRequest(model=GenericFakeChatModel(messages=iter([])), messages=messages,
                     tools=[], state={"messages": messages}),
        capture,
    )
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
