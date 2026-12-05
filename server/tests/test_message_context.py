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

from app.chat.messages import dump_messages, history_messages, load_messages, prepare_model_messages
from app.chat.middleware.summary import BudgetedSummary, _collect_attachment_refs
from app.chat.middleware.filesystem import WorkspaceFilesystemMiddleware
from app.chat.workspace import ChatPrincipal, build_backend
from app.chat.middleware.tokens import IMAGE_TOKEN_ESTIMATE, estimate_context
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
    request = await prepare_model_messages(messages, workspace_root=tmp_path, cfg=settings,
                                           allow_images=True)
    assert not any(block.get("type") == "image" for block in request[0].content)
    assert "attachments/1.png" in request[0].text
    assert base64.b64decode(request[2].content[1]["base64"]) == b"current-image"
    assert "extras" not in json.dumps([message.content for message in request])
    saved = dump_messages(messages, preserve_reasoning=True)
    assert "base64" not in json.dumps(saved)
    assert load_messages(saved)[2].content[1]["url"] == "/attachments/2.png"


async def test_text_model_does_not_read_image_file(tmp_path: Path) -> None:
    """文本模式只提供复看入口，不读取不存在的图片原件。"""
    request = await prepare_model_messages([image_message(1)], workspace_root=tmp_path,
                                           cfg=settings, allow_images=False)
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
    stored = dump_messages(messages, preserve_reasoning=True)
    assert "base64" not in json.dumps(stored)
    assert "deepagents_blob" not in json.dumps(stored)
    restored = load_messages(stored)
    request_messages = await prepare_model_messages(restored, workspace_root=principal.workspace_dir,
                                                    cfg=settings, allow_images=True)
    assert base64.b64decode(request_messages[-1].content[0]["base64"]) == b"tool-image"
    historic = history_messages(restored)
    assert historic[-1].content[0]["type"] == "text"
    assert "review" in historic[-1].text


def test_token_estimation_ignores_internal_attachment_metadata() -> None:
    """附件元数据不计入供应商文本估算，图片只按视觉常量计数。"""
    message = image_message(1)
    details: dict[str, int] = {}
    first = estimate_context([message], details=details)
    message.content[1]["extras"]["filename"] = "很长的内部展示名称" * 1000
    assert estimate_context([message]) == first
    assert details["multimodal"] == IMAGE_TOKEN_ESTIMATE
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
