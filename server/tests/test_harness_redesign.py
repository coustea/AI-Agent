"""Harness 架构重构回归测试：覆盖中间件顺序、状态隔离、摘要、守卫、有界流与 API DTO。"""

from __future__ import annotations

import asyncio
import base64
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest
from langchain.agents import create_agent
from langchain.agents.middleware import ToolErrorMiddleware
from langchain.agents.middleware.types import ModelRequest, ModelResponse, ToolCallRequest
from langchain_core.exceptions import ContextOverflowError
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage, HumanMessage, ToolMessage
from PIL import Image

from app.agent.harness.context.images import (
    CONTENT_FULL,
    TURN_ATTACHMENT_STATE,
    TurnAttachmentState,
    encode_model_messages,
    image_block,
    materialize_model_text,
)
from app.agent.harness.context.tokens import (
    IMAGE_CAPTION_FLAG,
    count_context_tokens,
    estimate_context,
    estimate_message_tokens,
)
from app.agent.harness.middleware.context import ToolHistoryMiddleware
from app.agent.harness.middleware.media import ToolMediaMiddleware, store_tool_media
from app.agent.harness.middleware.model_input import (
    ContextInputMiddleware,
    ModelInputMiddleware,
    ModelResponseMiddleware,
)
from app.agent.harness.middleware.summary import _fit_summary_text, build_summary_middleware
from app.agent.harness.middleware.tool_guard import (
    FileMutationMiddleware,
    ShellGuardMiddleware,
    check_command,
)
from app.agent.harness.middleware.trace import ModelTraceMiddleware
from app.agent.prompts.loader import load_prompt
from app.agent.runtime.backend import AsyncLocalShellBackend
from app.agent.runtime.contracts import ChatPrincipal
from app.agent.runtime.errors import format_tool_error
from app.agent.runtime.model import ReasoningChatOpenAI
from app.core.config import settings
from app.core.logger import CURRENT_CALL_ID
from tests.conftest import make_test_client, workspace_backend
from tests.test_chat_api_sse import ScriptAgent, login


class _BoundFakeModel(GenericFakeChatModel):
    """支持 bind_tools 的轻量测试模型。"""

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        """原样返回自身以配合 create_agent 绑定工具。"""
        return self


def _png_bytes() -> bytes:
    """生成最小合法 PNG 字节流。"""
    buf = BytesIO()
    Image.new("RGB", (4, 4), "red").save(buf, format="PNG")
    return buf.getvalue()


async def test_tool_error_wraps_tool_media_and_strips_mime_params(tmp_path: Path) -> None:
    """ToolMediaMiddleware 置于 ToolErrorMiddleware 内侧：坏媒体转为错误回执，MIME 参数正确剥离。"""
    good_b64 = base64.b64encode(_png_bytes()).decode("ascii")
    good_msg = ToolMessage(
        content=[{"type": "image_url", "image_url": {"url": f"data:image/png;charset=utf-8;base64,{good_b64}"}}],
        tool_call_id="c-good",
        name="chart",
    )
    stored = await store_tool_media(good_msg, tmp_path)
    assert isinstance(stored.content, list)
    block = stored.content[0]
    assert isinstance(block, dict)
    assert block["mime_type"] == "image/png"
    assert block["extras"]["stored"].endswith(".png")

    # 损坏的 base64 在 ToolErrorMiddleware + ToolMediaMiddleware 组合下转换为错误 ToolMessage，不崩溃。
    err_mw = ToolErrorMiddleware(on_error=format_tool_error)
    media_mw = ToolMediaMiddleware(tmp_path)
    request = ToolCallRequest(
        tool_call={"id": "c-bad", "name": "chart", "args": {}},
        tool=None,
        state={},
        runtime=None,  # type: ignore[arg-type]
    )

    async def bad_tool(_req: ToolCallRequest) -> ToolMessage:
        """返回无法解码的内联媒体块。"""
        return ToolMessage(
            content=[{"type": "image_url", "image_url": {"url": "data:image/png;base64,!!!not-base64!!!"}}],
            tool_call_id="c-bad",
            name="chart",
        )

    async def run_media(req: ToolCallRequest) -> ToolMessage:
        """经 ToolMediaMiddleware 处理工具输出。"""
        result = await media_mw.awrap_tool_call(req, bad_tool)
        assert isinstance(result, ToolMessage)
        return result

    handled = await err_mw.awrap_tool_call(request, run_media)
    assert isinstance(handled, ToolMessage)
    assert handled.status == "error"
    assert "base64" in str(handled.content)


async def test_shell_guard_handles_empty_quotes_and_mutation_lock_survives_double_cancel(
    tmp_path: Path,
) -> None:
    """空引号重定向不触发 IndexError；FileMutationMiddleware 连续二次取消时仍等待写入完成再释锁。"""
    assert check_command('echo hi > ""') is None
    assert check_command('echo hi > "unclosed') is None
    assert check_command("echo hi > /dev/sda") is not None

    guard_mw = ShellGuardMiddleware()
    req = ToolCallRequest(
        tool_call={"id": "c-sh", "name": "execute", "args": {"command": 'echo hi > ""'}},
        tool=None,
        state={},
        runtime=None,  # type: ignore[arg-type]
    )

    async def ok_handler(_r: ToolCallRequest) -> ToolMessage:
        """模拟正常命令返回。"""
        return ToolMessage(content="ok", tool_call_id="c-sh", name="execute")

    res = await guard_mw.awrap_tool_call(req, ok_handler)
    assert isinstance(res, ToolMessage) and res.content == "ok"

    backend = workspace_backend(tmp_path)
    mutation_mw = FileMutationMiddleware(backend=backend)
    started = asyncio.Event()
    finish_write = asyncio.Event()
    write_finished = False

    async def slow_write(_r: ToolCallRequest) -> ToolMessage:
        """模拟不可中断的原子写入过程。"""
        nonlocal write_finished
        started.set()
        await finish_write.wait()
        write_finished = True
        return ToolMessage(content="written", tool_call_id="c-w", name="write_file")

    write_req = ToolCallRequest(
        tool_call={"id": "c-w", "name": "write_file", "args": {"file_path": "/a.txt", "content": "x"}},
        tool=None,
        state={},
        runtime=None,  # type: ignore[arg-type]
    )
    task = asyncio.create_task(mutation_mw.awrap_tool_call(write_req, slow_write))
    await started.wait()
    # 连续发起两次取消，验证锁不会被提前释放。
    task.cancel()
    await asyncio.sleep(0.01)
    assert not task.done()
    task.cancel()
    await asyncio.sleep(0.01)
    assert not task.done()
    assert not write_finished
    finish_write.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert write_finished


async def test_allow_images_false_never_mutates_persisted_graph_state(tmp_path: Path) -> None:
    """allow_images=False 仅在模型请求副本中降级图片，绝不覆写持久 state['messages']；工具清理仍正常持久。"""
    img_path = tmp_path / "attachments" / "demo.png"
    img_path.parent.mkdir(parents=True, exist_ok=True)
    img_path.write_bytes(_png_bytes())
    ref = {
        "attachment_id": "att-1",
        "filename": "demo.png",
        "kind": "image",
        "mime": "image/png",
        "stored": "attachments/demo.png",
    }
    captured_reqs: list[list[BaseMessage]] = []

    class _InspectModel(_BoundFakeModel):
        """记录实际发往模型的请求消息。"""

        def _generate(self, messages: list[BaseMessage], *args: Any, **kwargs: Any) -> Any:
            """保存每轮收到的消息列表。"""
            captured_reqs.append(list(messages))
            return super()._generate(messages, *args, **kwargs)

    model = _InspectModel(messages=iter([AIMessage(content="收到")]))
    graph = create_agent(
        model=model,
        middleware=[
            ContextInputMiddleware(allow_images=False, source_id="src"),
            ToolHistoryMiddleware(trigger=1, clear_at_least=1, keep=0),
            ModelInputMiddleware("tutor", workspace_backend(tmp_path)),
            ModelResponseMiddleware(source_id="src"),
        ],
    )
    state = await graph.ainvoke({
        "messages": [
            HumanMessage(id="u1", content=[{"type": "text", "text": "看图"}, image_block(ref)]),
            AIMessage(id="a1", content="", tool_calls=[{"id": "tc1", "name": "read_file", "args": {"file_path": "/x"}}]),
            ToolMessage(id="t1", content="冗长工具输出" * 80, tool_call_id="tc1", name="read_file"),
        ]
    })
    # 持久图状态中：原始用户图片块必须保持原样未被降级覆盖，而工具回执已通过 ToolHistoryMiddleware 清理。
    persisted_user = state["messages"][0]
    assert isinstance(persisted_user.content, list)
    assert persisted_user.content[1]["type"] == "image"
    assert state["messages"][2].content == "[cleared]"
    # 模型实际收到的请求副本中：图片已被降级为文本引用。
    sent_user = next(m for m in captured_reqs[0] if isinstance(m, HumanMessage))
    assert isinstance(sent_user.content, list)
    assert all(isinstance(b, dict) and b.get("type") != "image" for b in sent_user.content)


async def test_model_response_emits_pre_strip_reasoning_and_post_strip_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """非流式最终回复同时带 reasoning_content 与尾标时，model_response 保留完整思考且正文已剥离尾标。"""
    emitted: list[dict[str, Any]] = []
    monkeypatch.setattr("app.agent.harness.metrics.publish_event", emitted.append)

    reply = AIMessage(
        content="最终结论。\n<attachment_analyses>[]</attachment_analyses>",
        additional_kwargs={"reasoning_content": "完整内部推理步骤"},
    )
    mw = ModelResponseMiddleware(source_id="src", agent_name="tutor", emit_response=True)
    req = ModelRequest(model=_BoundFakeModel(messages=iter([])), messages=[HumanMessage(content="问")], tools=[], state={})

    async def _handler(_req: ModelRequest) -> ModelResponse:
        """返回非流式带思考和尾标的回复。"""
        return ModelResponse(result=[reply])

    call_token = CURRENT_CALL_ID.set("call-nonstream-1")
    try:
        res = await mw.awrap_model_call(req, _handler)
    finally:
        CURRENT_CALL_ID.reset(call_token)

    cleaned = res.result[0]
    assert isinstance(cleaned, AIMessage)
    assert cleaned.content == "最终结论。"
    assert "reasoning_content" not in cleaned.additional_kwargs
    resp_events = [e for e in emitted if e.get("type") == "model_response"]
    assert len(resp_events) == 1
    assert resp_events[0]["call_id"] == "call-nonstream-1"
    assert resp_events[0]["text"] == "最终结论。"
    assert resp_events[0]["reasoning"] == "完整内部推理步骤"

    # ModelTraceMiddleware 在无 LangGraph 流环境下直接调用也不应因 get_stream_writer 报错。
    principal = ChatPrincipal("u", "c", tmp_path / "ws", tmp_path / "mem")
    trace_mw = ModelTraceMiddleware("tutor", principal=principal)
    assert trace_mw.agent_name == "tutor"


async def test_overflow_summarization_preserves_current_doc_and_caps_summary_input(
    tmp_path: Path,
) -> None:
    """溢出触发摘要成功缩减后不无条件丢弃当前轮文档正文，且超长摘要输入被严格裁剪至预算内。"""
    doc_ref = {
        "attachment_id": "doc-1",
        "filename": "notes.md",
        "kind": "text",
        "stored": "attachments/doc-1.md",
        "extracted_path": "attachments/doc-1.extracted.md",
        "content_state": CONTENT_FULL,
    }
    doc_text = "关键文档正文内容 " * 40
    current_user = HumanMessage(
        id="u-cur",
        content=[{"type": "text", "text": doc_text, "extras": doc_ref}],
    )
    history: list[BaseMessage] = [
        HumanMessage(id="u0", content="旧问题 " * 140),
        AIMessage(id="a0", content="旧回答 " * 140),
        current_user,
    ]
    cfg = replace(
        settings,
        agent=replace(
            settings.agent,
            llm=replace(settings.agent.llm, max_output_tokens=256),
            context=replace(
                settings.agent.context,
                context_window=4096,
                summary_target_ratio=0.2,
            ),
        ),
    )
    summary_model = _BoundFakeModel(messages=iter([AIMessage(content="简短历史摘要")]))
    backend = workspace_backend(tmp_path)
    summary_mw = build_summary_middleware(summary_model, name="tutor", backend=backend, cfg=cfg)

    calls: list[list[BaseMessage]] = []

    async def handler(req: ModelRequest) -> ModelResponse:
        """首次调用模拟供应商上下文溢出，摘要缩减后的第二次调用成功返回。"""
        calls.append(list(req.messages))
        if len(calls) == 1:
            raise ContextOverflowError("context length exceeded")
        return ModelResponse(result=[AIMessage(content="基于完整文档的回答")])

    req = ModelRequest(model=summary_model, messages=history, tools=[], state={"messages": history})
    result = await summary_mw.awrap_model_call(req, handler)
    assert len(calls) == 2
    # 第二次请求中当前轮文档正文应完整保留（未被无条件降级为 CONTENT_REFERENCE）。
    sent_doc_msg = next(m for m in calls[1] if m.id == "u-cur")
    assert doc_text in str(sent_doc_msg.content)
    assert result is not None

    # 验证 _fit_summary_text 严格将超长待摘要文本裁剪进预算内，并保留首尾。
    huge = "头部背景" + ("中间冗余段落" * 5000) + "尾部最新进展"
    fitted = _fit_summary_text(huge, 400)
    assert count_context_tokens([HumanMessage(content=fitted)]) <= 450
    assert "头部背景" in fitted and "尾部最新进展" in fitted


async def test_turn_attachment_cache_avoids_repeated_resolve_and_tokens_sig_is_accurate(
    tmp_path: Path,
) -> None:
    """同一轮次多次 materialize/encode 仅解析一次附件；tokens 指纹感知等长变更并排除图片身份标签。"""
    img_path = tmp_path / "attachments" / "a.png"
    img_path.parent.mkdir(parents=True, exist_ok=True)
    img_path.write_bytes(_png_bytes())
    ref = {
        "attachment_id": "att-cache-1",
        "filename": "a.png",
        "kind": "image",
        "mime": "image/png",
        "stored": "attachments/a.png",
    }
    resolve_calls = 0

    async def resolver(key: str) -> str | None:
        """计数异步解析次数。"""
        nonlocal resolve_calls
        resolve_calls += 1
        return "att-cache-1" if key in {"att-cache-1", "attachments/a.png"} else None

    state = TurnAttachmentState()
    token = TURN_ATTACHMENT_STATE.set(state)
    try:
        msgs: list[BaseMessage] = [HumanMessage(content=[{"type": "text", "text": "看图"}, image_block(ref)])]
        step1 = await materialize_model_text(msgs, resolve_attachment=resolver)
        step2 = await materialize_model_text(step1, resolve_attachment=resolver)
        encoded = await encode_model_messages(
            step2, workspace_backend(tmp_path), agent_name="tutor",
            resolve_attachment=resolver, materialize=False,
        )
        assert step2 is step1
        assert resolve_calls == 1
        assert "att-cache-1" in state.accessed_for("tutor:root")
        assert encoded is not step2
    finally:
        TURN_ATTACHMENT_STATE.reset(token)

    # tokens 指纹：等长 ASCII -> 中文变更必须重新估算；IMAGE_CAPTION_FLAG 不计入 details["attachments"]；缺 text 键不报错。
    msg = HumanMessage(content="abcd")
    ascii_tokens, _ = estimate_message_tokens(msg)
    msg.content = "中文字符"
    cjk_tokens, _ = estimate_message_tokens(msg)
    assert cjk_tokens > ascii_tokens

    caption_msg = HumanMessage(content=[
        {"type": "text", "text": "[已读图片 | attachment_id=att-1]", "extras": {"attachment_id": "att-1", IMAGE_CAPTION_FLAG: True}},
        {"type": "text"},
    ])
    details: dict[str, int] = {}
    estimate_context([caption_msg], details=details)
    assert details.get("attachments", 0) == 0


async def test_shell_backend_bounded_output_and_subagent_prompt_and_http_contracts(
    tmp_path: Path, test_engine: Any, temp_roots: tuple[Path, Path],
) -> None:
    """Shell 有界流截断生效、subagent 提示词可加载、HTTP RunResp 隐藏 active_key 且 UnsafePathError 返回 400。"""
    shell = AsyncLocalShellBackend(root_dir=tmp_path, timeout=10, max_output_bytes=256)
    res = await shell.aexecute("python3 -c \"print('X' * 5000)\"")
    assert res.truncated is True
    assert res.exit_code == 0
    assert len(res.output.encode("utf-8")) < 512

    subagent_prompt = load_prompt("middleware/subagent", variables=("available_agents",))
    assert "{available_agents}" in subagent_prompt.body

    async with make_test_client(
        agent=ScriptAgent(), workspace_root=temp_roots[0], memory_root=temp_roots[1],
    ) as client:
        headers = await login(client)
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        created = await client.post(
            f"/api/v1/conversations/{conv}/runs",
            headers=headers,
            json={"action": "send", "content": [{"type": "text", "text": "hello"}]},
        )
        assert created.status_code == 202
        data = created.json()["data"]
        assert "active_key" not in data
        assert data["conversation_id"] == conv
        # 全局 UnsafePathError 映射返回 400
        bad_output = await client.get(
            f"/api/v1/conversations/{conv}/outputs/.hidden.txt",
            headers=headers,
        )
        assert bad_output.status_code == 400
        # 消费完流后检查 GET /runs/{id} 同样不泄露 active_key
        await client.get(f"/api/v1/runs/{data['id']}/events", headers=headers)
        fetched = await client.get(f"/api/v1/runs/{data['id']}", headers=headers)
        assert fetched.status_code == 200
        assert "active_key" not in fetched.json()["data"]


def test_reasoning_model_marks_model_source_on_content_chunk() -> None:
    """流式首个内容分片即携带 model_source，不依赖 finish_reason 帧。"""
    client = ReasoningChatOpenAI(
        model="demo", api_key="k", base_url="http://127.0.0.1:9999/v1", model_source="src-1",
    )
    chunk = client._convert_chunk_to_generation_chunk(
        {"choices": [{"delta": {"content": "hello", "reasoning_content": "think"}, "finish_reason": None}]},
        AIMessageChunk,
        None,
    )
    assert chunk is not None
    assert chunk.message.response_metadata["model_source"] == "src-1"
    assert chunk.message.additional_kwargs["reasoning_content"] == "think"
