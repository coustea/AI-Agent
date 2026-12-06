"""标准附件消息、临时编码及连续摘要索引回归。"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain.agents.middleware.types import ToolCallRequest
from langgraph.types import Command

from app.agent.messages import (
    dump_messages,
    history_messages,
    load_messages,
    encode_model_messages,
)
from app.agent.middleware.summary import BudgetedSummary, _collect_attachment_refs
from app.agent.middleware.filesystem import WorkspaceFilesystemMiddleware
from app.agent.contracts import ChatPrincipal
from app.agent.backend import build_backend
from app.agent.tokens import estimate_context
from app.config import settings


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
    messages = [*history_messages([image_message(1), AIMessage(content="第一张图的分析")]),
                image_message(2)]
    request = await encode_model_messages(messages, workspace_root=tmp_path, cfg=settings)
    assert not any(block.get("type") == "image" for block in request[0].content)
    assert "attachments/1.png" in request[0].text
    assert base64.b64decode(request[2].content[1]["base64"]) == b"current-image"
    assert "extras" not in json.dumps([message.content for message in request])
    saved = dump_messages(messages)
    assert "base64" not in json.dumps(saved)
    assert load_messages(saved)[2].content[1]["url"] == "/attachments/2.png"


async def test_text_model_does_not_read_image_file(tmp_path: Path) -> None:
    """文本模式只提供复看入口，不读取不存在的图片原件。"""
    from langchain.agents.middleware.types import ModelRequest, ModelResponse
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from app.agent.middleware.model_input import ContextInputMiddleware

    messages = [image_message(1)]
    model = GenericFakeChatModel(messages=iter([]))
    filtered = ContextInputMiddleware(allow_images=False, source_id="test")
    request = []

    async def capture(prepared: ModelRequest) -> ModelResponse:
        """捕获能力过滤后的实际文本请求。"""
        request.extend(await encode_model_messages(prepared.messages, workspace_root=tmp_path, cfg=settings))
        return ModelResponse(result=[])

    await filtered.awrap_model_call(ModelRequest(model=model, messages=messages, state={}), capture)
    assert "review" in request[0].text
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
    request_messages = await encode_model_messages(restored, workspace_root=principal.workspace_dir,
                                                    cfg=settings)
    assert base64.b64decode(request_messages[-1].content[0]["base64"]) == b"tool-image"
    historic = history_messages(restored)
    assert historic[-1].content[0]["type"] == "text"
    assert "review" in historic[-1].text


def test_token_estimation_ignores_internal_attachment_metadata() -> None:
    """附件元数据不计入供应商文本估算，图片直接跳过。"""
    message = image_message(1)
    details: dict[str, int] = {}
    first = estimate_context([message], details=details)
    message.content[1]["extras"]["filename"] = "很长的内部展示名称" * 1000
    assert estimate_context([message]) == first
    assert "multimodal" not in details
    assert first == estimate_context([HumanMessage(content=message.content[0]["text"])])
    historic = history_messages([image_message(1)])
    assert estimate_context(historic, details=details)["user"] > 0


async def test_two_summaries_keep_recent_structured_attachment_index(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """摘要索引经过序列化和第二次摘要后仍保留最近十二项且不重复。"""
    async def summary_stub(self: Any, messages: Any) -> str:
        """隔离摘要模型，测试索引跨框架摘要消息和持久化传递。"""
        return "本轮已分析附件。"

    monkeypatch.setattr("deepagents.middleware.summarization.SummarizationMiddleware._acreate_summary",
                        summary_stub)
    middleware = object.__new__(BudgetedSummary)
    middleware.attachment_refs = []
    summary = await middleware._acreate_summary([image_message(i) for i in range(14)])
    first = middleware._build_new_messages_with_path(summary, "/conversation_history/a.md")
    assert first[0].additional_kwargs["lc_source"] == "summarization"
    assert len(_collect_attachment_refs(first)) == 12
    assert _collect_attachment_refs(first)[0]["attachment_id"] == "2"
    restored = load_messages(dump_messages(first))
    summary = await middleware._acreate_summary([*restored, image_message(13), image_message(14)])
    second = middleware._build_new_messages_with_path(summary, None)
    refs = _collect_attachment_refs(second)
    assert [ref["attachment_id"] for ref in refs] == [str(i) for i in range(3, 15)]
    assert "base64" not in json.dumps(dump_messages(second))


def test_text_estimates_survive_restore_and_skip_images(monkeypatch: pytest.MonkeyPatch) -> None:
    """跨轮恢复复用正文估值，变化消息和图片说明单独入账。"""
    from app.agent import tokens
    from app.agent.messages import project_reasoning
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
    from app.agent.contracts import RunResult
    from app.agent.stream import stream_graph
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

    result = RunResult()
    principal = ChatPrincipal("u", "c", tmp_path, tmp_path / "memory")
    events = [event async for event in stream_graph(
        SnapshotGraph(), [question], result, principal=principal, cfg=settings,
    )]
    expected = estimate_context([question, answer])
    assert result.context_breakdown == expected
    assert result.context_tokens == sum(expected.values())
    assert next(data for event, data in events if event == "context")["context_tokens"] == sum(before.values())


def test_image_token_extension_receives_only_image_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    """图片估算入口可替换，默认忽略图片且不处理编码数据。"""
    from app.agent import tokens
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
    from app.agent.middleware.model_input import ModelResponseMiddleware
    import app.agent.middleware.model_input as inputs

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
    import app.agent.middleware.context as context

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
