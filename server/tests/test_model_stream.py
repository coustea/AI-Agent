"""真实本地 HTTP 流的总时限、停流、取消与工具调用原子性回归。"""

from __future__ import annotations

import asyncio
import email.utils
import hashlib
import json
import socket
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import openai
import pytest
from langchain_core.tools import BaseTool
import pytest_asyncio
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from langchain_core.exceptions import (
    ContextOverflowError,
    ModelAPIError,
    ModelAuthenticationError,
    ModelConnectionError,
    ModelInvalidRequestError,
    ModelRateLimitError,
    ModelTimeoutError,
)
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from app.agent.runtime.contracts import AgentRunContext, ChatPrincipal, RunOutcome, StreamEvent
from app.agent.roles.tutor import build_tutor_agent
from app.agent.tools.vision import get_vision_client
from app.agent.runtime.model import (
    ACTIVE_MODEL_STREAM,
    ModelProtocolError,
    ModelRetryPolicy,
    ModelStreamState,
    ReasoningChatOpenAI,
    build_chat_model,
    configure_model_thinking,
)
from app.agent.harness.context.images import TURN_ATTACHMENT_STATE, TurnAttachmentState
from app.agent.harness.context.input import AttachmentMeta, build_user_message as build_context_message
from app.agent.harness.context.messages import snapshot_messages
from app.agent.runtime.errors import format_run_error
from app.agent.runtime.stream import stream_graph
from langchain_core.tools import ToolException
from app.agent.runtime.backend import build_backend
from app.core.config import AppSettings, settings
from tests.token_support import capture_correlation_headers, install_runtime


@pytest_asyncio.fixture
async def model_server(tmp_path: Path) -> AsyncIterator[SimpleNamespace]:
    """提供可控 OpenAI 流式端点，并记录请求及断连，完全不访问供应商。"""
    app = FastAPI()
    state = SimpleNamespace(
        attempts={}, closed={}, requests=[], headers=[], target=tmp_path / "must-not-exist.txt",
        correlation=[],
    )

    class CorrelationHeaderASGI:
        """纯 ASGI 中间件：记录并回显 X-Run-ID/X-Call-ID，不缓冲流式响应体。"""

        def __init__(self, app: Any) -> None:
            """保存被包裹的 ASGI 应用。"""
            self.app = app

        async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
            """在响应开始消息中补充关联头，并记录本次请求携带的头部。"""
            if scope.get("type") != "http":
                await self.app(scope, receive, send)
                return
            headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers") or []}
            state.correlation.append(capture_correlation_headers(headers))
            extras = [
                (name.lower().encode(), headers[name.lower()].encode())
                for name in ("X-Run-ID", "X-Call-ID") if headers.get(name.lower())
            ]

            async def send_with_headers(message: dict[str, Any]) -> None:
                """为 http.response.start 追加关联响应头。"""
                if message["type"] == "http.response.start" and extras:
                    existing = {name.lower() for name, _ in message.get("headers") or []}
                    merged = list(message.get("headers") or [])
                    merged.extend((name, value) for name, value in extras if name not in existing)
                    message = {**message, "headers": merged}
                await send(message)

            await self.app(scope, receive, send_with_headers)

    app.add_middleware(CorrelationHeaderASGI)

    @app.post("/v2/chat/completions")
    @app.post("/v1/chat/completions")
    async def completions(request: Request) -> Response:
        """按模型名选择连续出包、停流、残缺工具参数或正常完成场景。"""
        payload = await request.json()
        state.requests.append(payload)
        state.headers.append(request.headers.get("authorization"))
        mode = payload["model"]
        state.attempts[mode] = state.attempts.get(mode, 0) + 1
        attempt = state.attempts[mode]
        if mode == "multi-role" and not payload.get("stream"):
            text_blob = json.dumps(payload.get("messages") or [], ensure_ascii=False)
            content = "历史摘要" if "# 摘要任务" in text_blob else "视觉检查完成"
            return JSONResponse({
                "id": "reply", "object": "chat.completion", "created": 1, "model": mode,
                "choices": [{"index": 0, "finish_reason": "stop", "message": {
                    "role": "assistant", "content": content,
                }}],
                "usage": {
                    "prompt_tokens": 9, "completion_tokens": 4, "total_tokens": 13,
                    "usage_source": "provider",
                },
            })
        if mode == "unsupported-image":
            # 只有明确携带图片块时模拟 400 不支持图片错误；降级为纯文本引用后返回流式完成。
            user_content = (payload.get("messages") or [{}])[-1].get("content")
            if isinstance(user_content, list) and any(
                isinstance(b, dict) and b.get("type") in {"image", "image_url"}
                for b in user_content
            ):
                return JSONResponse(status_code=400, content={"error": {
                    "message": "image input is not supported - hint: you may need to provide the mmproj",
                    "type": "invalid_request_error",
                }})
            if not payload.get("stream"):
                return JSONResponse({
                    "id": "reply", "object": "chat.completion", "created": 1, "model": mode,
                    "choices": [{"index": 0, "finish_reason": "stop", "message": {
                        "role": "assistant", "content": "已按视觉工具路径完成",
                    }}],
                })
        if mode == "vision-retry" and attempt == 1:
            return JSONResponse(status_code=429, headers={"Retry-After": "0.05"}, content={"detail": "rate limit"})
        if mode == "retry-once" and attempt == 1:
            return JSONResponse(status_code=503, headers={"Retry-After": "0.01"}, content={"detail": "temporary"})
        if mode == "bad-request":
            return JSONResponse(status_code=400, content={"error": {
                "message": "invalid request", "type": "invalid_request_error",
            }})
        if mode in {"summary-recovery", "summary-exhausted", "summary-main-error"}:
            fail = mode == "summary-exhausted" or attempt <= 2
            if mode == "summary-main-error":
                fail = False
            if fail and not payload.get("stream"):
                async def broken_json() -> AsyncIterator[bytes]:
                    """在响应体传输途中断开，重现完整响应聚合之前的连接异常。"""
                    if attempt > 1:
                        yield b'{"choices":['
                    raise RuntimeError("simulate interrupted summary response")

                return StreamingResponse(broken_json(), media_type="application/json")
            if not payload.get("stream"):
                return JSONResponse({
                    "id": "summary", "object": "chat.completion", "created": 1, "model": mode,
                    "choices": [{"index": 0, "finish_reason": "stop", "message": {
                        "role": "assistant", "content": "## 当前目标\n继续完成任务，保留已执行步骤。",
                    }}],
                })
        if not payload.get("stream") and mode in {"complete", "vision-retry", "retry-once"}:
            return JSONResponse({
                "id": "reply", "object": "chat.completion", "created": 1, "model": mode,
                "choices": [{"index": 0, "finish_reason": "stop", "message": {
                    "role": "assistant", "content": "完成",
                }}],
            })
        if not payload.get("stream") and mode == "reasoning-tool":
            return JSONResponse({
                "id": "reply", "object": "chat.completion", "created": 1, "model": mode,
                "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
                    "role": "assistant", "content": None, "reasoning_content": "选择工具",
                    "tool_calls": [{"id": "t1", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}],
                }}],
            })
        if mode == "headers":
            await asyncio.sleep(0.8)

        async def events() -> AsyncIterator[str]:
            """发送真实 SSE 字节，并在客户端取消时记录生成器清理。"""
            def frame(delta: dict[str, Any], finish: str | None = None) -> str:
                """编码一个可被 OpenAI SDK 解析的分片。"""
                return "data: " + json.dumps({
                    "id": "same-message-id", "object": "chat.completion.chunk", "created": 1,
                    "model": mode, "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
                }) + "\n\n"

            def usage_frame() -> str:
                """编码带标准 Usage 的尾部分片，模拟 ModelGate 归一化结果。"""
                return "data: " + json.dumps({
                    "id": "same-message-id", "object": "chat.completion.chunk", "created": 1,
                    "model": mode, "choices": [],
                    "usage": {
                        "prompt_tokens": 9, "completion_tokens": 4, "total_tokens": 13,
                        "usage_source": "provider",
                    },
                }) + "\n\n"

            try:
                if mode == "multi-role":
                    system = str((payload.get("messages") or [{}])[0].get("content") or "")
                    finish_reason = "stop"
                    if "# 摘要任务" in system:
                        yield frame({"role": "assistant", "content": "历史摘要"})
                    elif "你是研究智能体" in system or "你是任务执行智能体" in system:
                        yield frame({"role": "assistant", "content": "子任务完成"})
                    elif any(
                        isinstance(message, dict) and message.get("role") == "tool"
                        for message in payload.get("messages") or []
                    ):
                        yield frame({"role": "assistant", "content": "主代理汇总完成"})
                    else:
                        finish_reason = "tool_calls"
                        yield frame({"role": "assistant", "content": "", "tool_calls": [
                            {
                                "index": 0, "id": "role-explore", "type": "function",
                                "function": {"name": "task", "arguments": json.dumps({
                                    "subagent_type": "explorer", "description": "阅读资料",
                                }, ensure_ascii=False)},
                            },
                            {
                                "index": 1, "id": "role-work", "type": "function",
                                "function": {"name": "task", "arguments": json.dumps({
                                    "subagent_type": "worker", "description": "检查文件",
                                }, ensure_ascii=False)},
                            },
                            {
                                "index": 2, "id": "role-review", "type": "function",
                                "function": {"name": "review", "arguments": json.dumps({
                                    "image_url": "https://example.test/image.png",
                                    "prompt": "检查图片",
                                }, ensure_ascii=False)},
                            },
                        ]})
                    yield frame({}, finish_reason)
                    # 结束帧后再发送 Usage 尾帧，与 ModelGate 流式顺序一致。
                    yield usage_frame()
                    yield "data: [DONE]\n\n"
                    return
                if mode in {"summary-recovery", "summary-exhausted", "summary-main-error"}:
                    if mode in {"summary-exhausted", "summary-main-error"} or attempt <= 2:
                        if attempt > 1:
                            for _ in range(6):
                                yield frame({"content": "残缺摘要"})
                        raise RuntimeError("simulate interrupted streaming summary")
                    yield frame({"content": "任务完成"})
                    yield frame({}, "stop")
                    yield "data: [DONE]\n\n"
                    return
                if mode == "stream-drop-first" and attempt == 1:
                    # 响应头已由 StreamingResponse 发出，在首包前直接断连触发 SDK 连接异常。
                    raise RuntimeError("simulate connection drop before first packet")
                if mode == "empty-close":
                    return
                if mode == "role-only-close" and attempt == 1:
                    yield frame({"role": "assistant", "content": ""})
                    return
                if mode == "function-call-close":
                    yield frame({
                        "role": "assistant", "content": "",
                        "function_call": {"name": "lookup", "arguments": '{"q":'},
                    })
                    return
                if mode == "finish-tail-drop":
                    yield frame({"role": "assistant", "content": "尾部完成"})
                    yield frame({}, "stop")
                    raise RuntimeError("simulate connection drop after finish")
                if mode == "planner":
                    yield frame({"role": "assistant", "content": "", "tool_calls": [{
                        "index": 0, "id": "plan", "type": "function", "function": {
                            "name": "SearchPlan",
                            "arguments": json.dumps({"keywords": ["并发"], "chunk_ids": [1]}),
                        },
                    }]})
                    yield frame({}, "tool_calls")
                    yield "data: [DONE]\n\n"
                    return
                if mode == "reasoning-tool":
                    yield frame({"role": "assistant", "reasoning": "选择", "content": ""})
                    yield frame({"reasoning": "工具", "tool_calls": [{
                        "index": 0, "id": "t1", "type": "function",
                        "function": {"name": "lookup", "arguments": "{}"},
                    }]})
                    yield frame({}, "tool_calls")
                    yield "data: [DONE]\n\n"
                    return
                if (
                    mode in {"complete", "unsupported-image", "stream-drop-first", "role-only-close"}
                    or mode == "retry-once" and attempt > 1
                ):
                    text = "已按视觉工具路径完成" if mode == "unsupported-image" else "完成"
                    yield frame({"role": "assistant", "content": text})
                    yield frame({}, "stop")
                    yield "data: [DONE]\n\n"
                    return
                delta: dict[str, Any] = {"role": "assistant", "content": "未完成正文"}
                if mode in {"partial", "eof", "invalidjson"}:
                    delta.update(reasoning_content="未完成思考", tool_calls=[{
                        "index": 0, "id": "unfinished", "type": "function", "function": {
                            "name": "write_file", "arguments": '{"file_path":'
                            + json.dumps(str(state.target)) + ',"content":"残缺正文',
                        },
                    }])
                yield frame(delta)
                if mode == "eof":
                    return  # HTTP 正常结束但供应商未发送完成标记。
                if mode == "invalidjson":
                    yield frame({}, "tool_calls")
                    yield "data: [DONE]\n\n"
                    return
                if mode == "continuous":
                    while True:
                        await asyncio.sleep(0.02)
                        yield frame({"content": "续"})
                elif mode == "keepalive":
                    # 模拟 NVIDIA NIM 在缓冲大工具参数期间持续发送 SSE 注释保活帧（总耗时 > timeout）。
                    for _ in range(6):
                        await asyncio.sleep(0.04)
                        yield ": keepalive\n\n"
                    yield frame({"content": "保活完成"})
                    yield frame({}, "stop")
                    yield "data: [DONE]\n\n"
                else:
                    await asyncio.sleep(2)
                    yield frame({}, "stop")
                    yield "data: [DONE]\n\n"
            finally:
                state.closed[mode] = state.closed.get(mode, 0) + 1

        return StreamingResponse(events(), media_type="text/event-stream")

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="off"))
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        async with asyncio.timeout(3):
            while not server.started:
                await asyncio.sleep(0.005)
        state.url = f"http://127.0.0.1:{sock.getsockname()[1]}/v1"
        yield state
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, 5)
        sock.close()


def local_config(server: SimpleNamespace, mode: str, *, timeout: float) -> AppSettings:
    """用独立 HTTP 超时和无效测试密钥构造本地模型配置。"""
    install_runtime(context_window=32768, max_output_tokens=2048)
    llm = replace(
        settings.agent.llm, api_key="test-only", base_url=server.url, model=mode,
        timeout=timeout, max_retries=0,
    )
    return replace(settings, agent=replace(settings.agent, llm=llm))


@pytest.mark.parametrize("thinking", [False, True])
@pytest.mark.parametrize("api_path", ["/v1", "/v2/"])
async def test_model_wire_parameters(
    model_server: SimpleNamespace, thinking: bool, api_path: str,
) -> None:
    """从实际 HTTP 请求核对思考参数、reasoning_effort、输出上限字段名和子任务覆写。"""
    cfg = local_config(model_server, "complete", timeout=5)
    cfg = replace(cfg, agent=replace(cfg.agent, llm=replace(
        cfg.agent.llm,
        top_p=0.95,
        base_url=model_server.url.removesuffix("/v1") + api_path,
    )))
    base = build_chat_model(cfg)
    assert base is not None
    assert build_chat_model(replace(cfg)) is base
    assert build_chat_model(replace(
        cfg, agent=replace(cfg.agent, llm=replace(cfg.agent.llm, temperature=0.61)),
    )) is not base
    client = configure_model_thinking(base, enable_thinking=thinking)
    assert client is not base
    assert client.client is base.client and client.async_client is base.async_client
    assert base.enable_thinking is False
    await client.bind(max_tokens=137).ainvoke("测试")
    payload = model_server.requests[-1]
    assert payload["reasoning_effort"] == ("high" if thinking else "none")
    assert payload["top_p"] == 0.95
    assert payload.get("max_completion_tokens", payload.get("max_tokens")) == 137


@pytest.mark.parametrize("main_thinking", [False, True])
async def test_summary_wire_parameters_follow_config(
    model_server: SimpleNamespace, tmp_path: Path, main_thinking: bool,
) -> None:
    """真实摘要请求固定关闭思考并保留采样，主对话遵循本轮思考开关与厂商字段规范。"""
    cfg = local_config(model_server, "complete", timeout=5)
    skills = tmp_path / "skills"
    skills.mkdir()
    install_runtime(context_window=32768, max_output_tokens=257)
    cfg = replace(cfg, skills_dir=skills, agent=replace(cfg.agent, llm=replace(
        cfg.agent.llm,
        temperature=0.71,
    )))
    base = build_chat_model(cfg)
    model = configure_model_thinking(base, enable_thinking=main_thinking)
    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    outcome: RunOutcome | None = None
    graph = build_tutor_agent(model, AgentRunContext(principal, cfg))
    history = [HumanMessage(content="历史约束" * 10000), AIMessage(content="已确认"),
               HumanMessage(content="继续")]
    async for item in stream_graph(graph, history, principal=principal, cfg=cfg):
        if isinstance(item, RunOutcome):
            outcome = item
    assert outcome is not None and outcome.final_message.content == "完成" and outcome.snapshot is not None
    assert outcome.snapshot.messages[0].additional_kwargs["lc_source"] == "summarization"
    summary_request, main_request = model_server.requests
    assert summary_request["reasoning_effort"] == "none"
    assert summary_request["temperature"] == 0.71
    assert "max_tokens" not in summary_request and "max_completion_tokens" not in summary_request
    assert main_request["reasoning_effort"] == ("high" if main_thinking else "none")
    assert "max_tokens" not in main_request and "max_completion_tokens" not in main_request
    if main_thinking:
        assert main_request["reasoning_effort"] == "high"
        assert main_request["temperature"] == 0.71
    else:
        assert main_request["temperature"] == 0.71
    assert base.enable_thinking is False


@pytest.mark.parametrize("mode", ["summary-recovery", "summary-exhausted"])
async def test_automatic_compaction_recovers_transport_and_preserves_checkpoint(
    model_server: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    """摘要响应中断可用尽重试，压缩进度可见，失败与成功均保存可恢复快照。"""
    def no_retry_delay(self: ModelRetryPolicy, retry: int, error: BaseException) -> float:
        """省略传输回归测试的退避等待。"""
        return 0.0

    monkeypatch.setattr(ModelRetryPolicy, "delay", no_retry_delay)
    cfg = local_config(model_server, mode, timeout=5)
    skills = tmp_path / "skills"
    skills.mkdir()
    cfg = replace(cfg, skills_dir=skills, agent=replace(
        cfg.agent, llm=replace(cfg.agent.llm, max_retries=2),
    ))
    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    history = [HumanMessage(content="历史约束" * 10000), AIMessage(content="已确认"),
               HumanMessage(content="继续")]
    model = build_chat_model(cfg)
    graph = build_tutor_agent(model, AgentRunContext(principal, cfg))
    try:
        items = [item async for item in stream_graph(graph, history, principal=principal, cfg=cfg)]
        outcome = items[-1]
        assert isinstance(outcome, RunOutcome)
        summary_requests = model_server.requests[:3]
        assert len(summary_requests) == 3
        assert all(request["stream"] is False for request in summary_requests)
        progress = [item.data for item in items if isinstance(item, StreamEvent)
                    and item.name == "progress" and item.data["phase"] == "summary"]
        assert {event["attempt"] for event in progress} >= {1, 2, 3}
        assert len({event["call_id"] for event in progress}) == 1
        assert progress[0]["state"] == "running"
        assert outcome.snapshot is not None
        if mode == "summary-recovery":
            assert outcome.status == "completed"
            assert len(model_server.requests) == 4 and model_server.requests[-1]["stream"] is True
            assert outcome.final_message.content == "任务完成"
            assert progress[-1]["state"] == "completed"
            assert "继续完成任务" in progress[-1]["summary"]
            assert progress[-1]["after_tokens"] < progress[-1]["before_tokens"]
            assert outcome.snapshot.messages[0].additional_kwargs["lc_source"] == "summarization"
        else:
            assert outcome.status == "failed" and outcome.retryable
            assert len(model_server.requests) == 3
            assert progress[-1]["state"] == "failed"
            assert len(outcome.snapshot.messages) == len(history)
            assert any("attempt=3/3" in note for note in outcome.exception.__notes__)
    finally:
        await model.root_async_client.close()
        model.root_client.close()


@pytest.mark.parametrize("terminal", ["failed", "cancelled"])
async def test_compaction_http_resume_replay_and_conversation_lock(
    model_server: SimpleNamespace, tmp_path: Path, test_engine: Any,
    monkeypatch: pytest.MonkeyPatch, terminal: str,
) -> None:
    """真实接口验证压缩占用、断点续跑、已完成工具去重和 Redis 过期后的摘要回放。"""
    from sqlmodel.ext.asyncio.session import AsyncSession

    from app.agent.roles import tutor
    from app.agent.harness.context.messages import dump_messages, load_messages
    from app.core.redis import get_redis, run_events_key
    from app.models import Conversation
    from tests.conftest import make_test_client, run_to_end
    from tests.test_chat_api_sse import login, parse_sse

    cfg = local_config(model_server, "summary-exhausted", timeout=5)
    skills = tmp_path / "skills"
    skills.mkdir()
    cfg = replace(cfg, skills_dir=skills)
    model = build_chat_model(cfg)
    def build_local_model(cfg: AppSettings) -> ReasoningChatOpenAI:
        """把生产 Agent 绑定到本地可控 HTTP 端点。"""
        return model

    monkeypatch.setattr(tutor, "build_chat_model", build_local_model)
    summary_entered = asyncio.Event()
    release_summary = asyncio.Event()
    original_generate = ReasoningChatOpenAI._agenerate

    async def gated_generate(self: ReasoningChatOpenAI, *args: Any, **kwargs: Any) -> Any:
        """在真实 HTTP 摘要请求前暂停，验证其他标签页无法同时写入。"""
        summary_entered.set()
        await release_summary.wait()
        return await original_generate(self, *args, **kwargs)

    monkeypatch.setattr(ReasoningChatOpenAI, "_agenerate", gated_generate)
    try:
        async with make_test_client(
            agent=tutor.TutorAgent(cfg=cfg), workspace_root=tmp_path / "chat",
            memory_root=tmp_path / "memory",
        ) as client:
            headers = await login(client)
            conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
            marker = tmp_path / "completed-tool.txt"
            marker.write_text("executed once")
            initial = [
                HumanMessage(content="历史目标" * 10000),
                AIMessage(content="", tool_calls=[{
                    "id": "already-done", "name": "execute",
                    "args": {"command": f"printf replayed >> {marker}"},
                }]),
                ToolMessage(content="executed once", tool_call_id="already-done", name="execute"),
            ]
            async with AsyncSession(test_engine) as session:
                conversation = await session.get(Conversation, conv)
                conversation.context_messages = dump_messages(initial)
                session.add(conversation)
                await session.commit()
            url = f"/api/v1/conversations/{conv}/runs"
            started = await client.post(url, headers=headers, json={
                "action": "send", "content": [{"type": "text", "text": "继续任务"}],
            })
            assert started.status_code == 202
            run_id = started.json()["data"]["id"]
            await asyncio.wait_for(summary_entered.wait(), 5)
            async with asyncio.timeout(5):
                while True:
                    entries = await get_redis().xrange(run_events_key(run_id))
                    if any(json.loads(fields["data"]).get("phase") == "summary" for _, fields in entries):
                        break
                    await asyncio.sleep(0.01)
            conflict = await client.post(url, headers=headers, json={
                "action": "send", "content": [{"type": "text", "text": "另一个标签页"}],
            })
            assert conflict.status_code == 409
            if terminal == "cancelled":
                cancelled = await client.post(f"/api/v1/runs/{run_id}/cancel", headers=headers)
                assert cancelled.json()["data"]["status"] == "cancelled"
                assert not model_server.requests
            release_summary.set()
            failed = parse_sse((await client.get(f"/api/v1/runs/{run_id}/events", headers=headers)).text)
            assert any(name == "progress" and data.get("phase") == "summary"
                       and data["state"] == terminal for name, data in failed)
            async with AsyncSession(test_engine) as session:
                conversation = await session.get(Conversation, conv)
                restored = load_messages(conversation.context_messages)
                assert any(isinstance(message, ToolMessage) and message.tool_call_id == "already-done"
                           for message in restored)
            # 端点恢复后复用保存的上下文，原来的工具结果已经配对，无需执行该工具。
            model.model_name = "summary-recovery"
            model_server.attempts["summary-recovery"] = 2
            resumed = parse_sse((await run_to_end(
                client, url, headers=headers, json={"action": "resume"},
            )).text)
            assert resumed[-1][0] == "done" and resumed[-1][1]["status"] == "completed"
            completed = [data for name, data in resumed if name == "progress"
                         and data.get("phase") == "summary" and data["state"] == "completed"]
            assert len(completed) == 1 and completed[0]["summary"]
            assert marker.read_text() == "executed once"
            history = (await client.get(f"/api/v1/conversations/{conv}/messages", headers=headers)).json()["data"]
            saved = [event for event in history[-1]["events"]
                     if event["name"] == "progress" and event["data"].get("phase") == "summary"]
            assert len(saved) == 1 and saved[0]["data"]["summary"] == completed[0]["summary"]
            resumed_id = history[-1]["run_id"]
            await get_redis().delete(run_events_key(resumed_id))
            cold = parse_sse((await client.get(f"/api/v1/runs/{resumed_id}/events", headers=headers)).text)
            assert any(name == "progress" and data.get("summary") == completed[0]["summary"]
                       for name, data in cold)
    finally:
        release_summary.set()
        await model.root_async_client.close()
        model.root_client.close()


async def test_completed_compaction_survives_next_model_failure(
    model_server: SimpleNamespace, tmp_path: Path,
) -> None:
    """压缩成功后的主回答断流仍保存新摘要，继续执行可复用已经提交的压缩结果。"""
    cfg = local_config(model_server, "summary-main-error", timeout=5)
    skills = tmp_path / "skills"
    skills.mkdir()
    cfg = replace(cfg, skills_dir=skills)
    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    history = [HumanMessage(content="历史目标" * 10000), AIMessage(content="已确认"),
               HumanMessage(content="继续")]
    model = build_chat_model(cfg)
    graph = build_tutor_agent(model, AgentRunContext(principal, cfg))
    try:
        items = [item async for item in stream_graph(graph, history, principal=principal, cfg=cfg)]
        outcome = items[-1]
        assert isinstance(outcome, RunOutcome) and outcome.status == "failed"
        assert outcome.snapshot.messages[0].additional_kwargs["lc_source"] == "summarization"
        assert "继续完成任务" in outcome.snapshot.messages[0].content
        assert len(model_server.requests) == 2
        progress = [item.data for item in items if isinstance(item, StreamEvent)
                    and item.name == "progress" and item.data["phase"] == "summary"]
        assert progress[-1]["state"] == "completed"
    finally:
        await model.root_async_client.close()
        model.root_client.close()


async def test_vision_wire_parameters_follow_config(
    review: BaseTool,
    model_server: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """图片分析和审核共享统一协议客户端，真实请求使用配置中的视觉生成参数与厂商字段。"""
    vision_cfg = replace(
        settings.agent.vision, model="complete",
        enable_thinking=False, temperature=0.57, timeout=0.5,
        top_p=0.81, seed=7,
    )
    monkeypatch.setattr("app.agent.tools.vision.settings", replace(
        settings, agent=replace(settings.agent, llm=replace(settings.agent.llm, base_url=model_server.url, api_key="test-only"), vision=vision_cfg),
    ))
    assert get_vision_client.cache_info().currsize == 0
    client, semaphore = get_vision_client()
    assert get_vision_client() == (client, semaphore)
    try:
        assert await review.ainvoke({"image_url": "https://example.test/image.png", "prompt": "分析图片"}) == "完成"
        image = tmp_path / "image.png"
        image.write_bytes(b"image")
        state_token = TURN_ATTACHMENT_STATE.set(TurnAttachmentState())
        try:
            assert await review.ainvoke({"image_url": "image.png", "prompt": "审核"}) == "完成"
        finally:
            TURN_ATTACHMENT_STATE.reset(state_token)
    finally:
        await client.root_async_client.close()
    assert len(model_server.requests) == 2
    assert model_server.headers == ["Bearer test-only", "Bearer test-only"]
    for payload, expected_image in zip(model_server.requests, ("https://example.test/image.png", "data:image/png;base64,aW1hZ2U="), strict=True):
        assert payload["temperature"] == 0.57
        assert "max_tokens" not in payload and "max_completion_tokens" not in payload
        assert payload["reasoning_effort"] == "none"
        assert payload["top_p"] == 0.81 and payload["seed"] == 7
        assert payload["model"] == "complete" and payload["stream"] is False
        assert payload["messages"][-1]["content"][1] == {
            "type": "image_url", "image_url": {"url": expected_image},
        }


async def test_vision_retries_http_rate_limit(
    review: BaseTool,
    model_server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """OpenAI 兼容服务返回限流时，遵循应用配置重试并返回图片分析正文。"""
    vision_cfg = replace(
        settings.agent.vision, model="vision-retry",
        timeout=1.0,
    )
    monkeypatch.setattr("app.agent.tools.vision.settings", replace(
        settings,
        agent=replace(
            settings.agent,
            llm=replace(settings.agent.llm, max_retries=1, base_url=model_server.url, api_key="test-only"),
            vision=vision_cfg,
        ),
    ))
    client, semaphore = get_vision_client()
    try:
        assert await review.ainvoke({"image_url": "https://example.test/image.png", "prompt": "分析图片"}) == "完成"
    finally:
        await client.root_async_client.close()
    assert client.max_retries == 0 and client.retry_limit == 1
    assert model_server.attempts["vision-retry"] == 2


@pytest.mark.parametrize("mode", ["native", "text"])
async def test_image_request_and_history_use_one_message_path(
    model_server: SimpleNamespace, tmp_path: Path, mode: str,
) -> None:
    """真实请求按模型配置携图，内部快照仅保留 Blob 引用且不含 Base64。"""
    cfg = local_config(model_server, "complete", timeout=5)
    skills = tmp_path / "skills"
    skills.mkdir()
    install_runtime(context_window=32768, max_output_tokens=2048, supports_vision=mode == "native")
    cfg = replace(cfg, skills_dir=skills)
    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    principal.workspace_dir.mkdir()
    image = b"test-image"
    (principal.workspace_dir / "image.png").write_bytes(image)
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2, role="tutor")
    meta = AttachmentMeta(
        attachment_id="img_001", filename="image.png", kind="image", mime="image/png",
        stored="image.png", sha256=hashlib.sha256(image).hexdigest(),
    )
    old_message = await build_context_message(
        [{"type": "text", "text": "旧图片"}, {"type": "image", "attachment_id": "img_001"}],
        attachments={"img_001": meta}, workspace_dir=principal.workspace_dir,
        text_budget=4000, backend=backend,
    )
    old_message.id = "old-user"
    filler = HumanMessage(
        id="filler-user", content="后续文字", additional_kwargs={"message_source": "user"},
    )
    message = await build_context_message(
        [{"type": "text", "text": "分析图片"}, {"type": "image", "attachment_id": "img_001"}],
        attachments={"img_001": meta}, workspace_dir=principal.workspace_dir,
        text_budget=4000, backend=backend,
    )
    message.id = "current-user"
    outcome: RunOutcome | None = None
    graph = build_tutor_agent(build_chat_model(cfg), AgentRunContext(principal, cfg))
    history = snapshot_messages([old_message, filler, AIMessage(content="历史图片已经分析")], keep_images=2)
    old_content = history[0].content
    assert "base64" not in json.dumps(old_content)
    async for item in stream_graph(graph, [*history, message], principal=principal, cfg=cfg):
        if isinstance(item, RunOutcome):
            outcome = item

    assert len(model_server.requests) == 1
    assert outcome is not None and outcome.final_message.content == "完成"
    content = model_server.requests[0]["messages"][-1]["content"]
    image_blocks = [
        block for block in content
        if isinstance(block, dict) and block.get("type") == "image_url"
    ] if isinstance(content, list) else []
    assert bool(image_blocks) is (mode == "native")
    if image_blocks:
        assert image_blocks[0]["image_url"]["url"].startswith("data:image/png;base64,")
    else:
        assert "/image.png" in json.dumps(content, ensure_ascii=False)
    assert "extras" not in json.dumps(content)
    assert outcome.snapshot is not None
    saved = next(msg for msg in outcome.snapshot.messages if msg.id == "current-user")
    assert saved.content == snapshot_messages([message], keep_images=2)[0].content
    saved_images = [block for block in saved.content if isinstance(block, dict) and block.get("type") == "image"]
    assert saved_images and saved_images[0]["extras"]["stored"] == "image.png"
    assert saved_images[0]["deepagents_blob"]
    assert "base64" not in json.dumps(saved.content)


async def test_vision_wire_timeout_uses_config(
    review: BaseTool,
    model_server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """视觉请求使用配置中的短超时且关闭额外重试，不等待服务端延迟结束。"""
    vision_cfg = replace(
        settings.agent.vision, model="headers",
        timeout=0.05,
    )
    monkeypatch.setattr("app.agent.tools.vision.settings", replace(
        settings,
        agent=replace(
            settings.agent,
            llm=replace(settings.agent.llm, max_retries=0, base_url=model_server.url, api_key="test-only"),
            vision=vision_cfg,
        ),
    ))
    client, semaphore = get_vision_client()
    try:
        with pytest.raises(ToolException, match="视觉模型暂时不可用") as raised:
            await review.ainvoke({"image_url": "https://example.test/image.png", "prompt": "分析图片"})
    finally:
        await client.root_async_client.close()
    assert isinstance(raised.value.__cause__, ModelTimeoutError)
    assert model_server.attempts["headers"] == 1


@pytest.mark.parametrize("stream,field,other_field", [
    (True, "reasoning", "reasoning_content"), (False, "reasoning_content", "reasoning"),
])
async def test_tool_reasoning_wire_scope(
    model_server: SimpleNamespace, stream: bool, field: str, other_field: str,
) -> None:
    """同一轮工具续写按原字段发送思考，换模型或开始新一轮后不再发送。"""
    cfg = local_config(model_server, "reasoning-tool", timeout=5)
    client = configure_model_thinking(build_chat_model(cfg), enable_thinking=True)
    assert client is not None
    client.streaming = stream
    question = HumanMessage(content="查资料")
    reply = await client.ainvoke([question])
    history = [question, reply, ToolMessage(content="资料", tool_call_id="t1")]
    await client.ainvoke(history)
    payload = model_server.requests[-1]
    assert payload["reasoning_effort"] == "high"
    assistant = payload["messages"][1]
    assert assistant[field] == "选择工具" and other_field not in assistant
    from app.agent.harness.context.messages import project_reasoning
    await client.ainvoke(project_reasoning([*history, HumanMessage(content="新问题")], cfg.agent.llm.source_id))
    assert not {field, other_field}.intersection(model_server.requests[-1]["messages"][1])
    other = build_chat_model(local_config(model_server, "complete", timeout=5))
    assert other is not None
    await other.ainvoke(project_reasoning(history, other.model_source))
    assert not {field, other_field}.intersection(model_server.requests[-1]["messages"][1])


@pytest.mark.parametrize("mode", ["headers", "idle"])
async def test_http_timeout_covers_headers_and_idle_stream(
    model_server: SimpleNamespace, mode: str,
) -> None:
    """响应头超时与流式分片停流均触发统一模型超时并关闭底层 HTTP 响应。"""
    model = build_chat_model(local_config(model_server, mode, timeout=0.1))
    assert model is not None
    try:
        with pytest.raises(ModelTimeoutError) as caught:
            await model.ainvoke("测试")
        if mode == "idle":
            async with asyncio.timeout(1):
                while not model_server.closed.get("idle"):
                    await asyncio.sleep(0.005)
        assert model_server.attempts[mode] == 1
    finally:
        await model.root_async_client.close()
        model.root_client.close()


async def test_sse_keepalive_comments_do_not_trigger_false_timeout(
    model_server: SimpleNamespace,
) -> None:
    """上游在工具参数缓冲期持续发送 SSE ':' 保活帧且总时长超过 timeout 时，不得触发误超时。"""
    model = build_chat_model(local_config(model_server, "keepalive", timeout=0.1))
    assert model is not None
    try:
        reply = await model.ainvoke("测试保活")
        assert "保活完成" in str(reply.content)
        assert model_server.attempts["keepalive"] == 1
    finally:
        await model.root_async_client.close()
        model.root_client.close()


async def test_cancellation_propagates_and_closes_response(model_server: SimpleNamespace) -> None:
    """用户取消原样传播，不被改成可重试的模型超时。"""
    model = build_chat_model(local_config(model_server, "idle", timeout=1))
    assert model is not None
    task = asyncio.create_task(model.ainvoke("测试"))
    try:
        async with asyncio.timeout(1):
            while not model_server.attempts.get("idle"):
                await asyncio.sleep(0.005)
        await asyncio.sleep(0.03)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        async with asyncio.timeout(1):
            while not model_server.closed.get("idle"):
                await asyncio.sleep(0.005)
        assert model_server.attempts["idle"] == 1
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await model.root_async_client.close()
        model.root_client.close()


async def test_midstream_failure_never_executes_partial_tool_arguments(
    model_server: SimpleNamespace, tmp_path: Path,
) -> None:
    """响应开始后断流只失败一次，残缺工具参数不落盘，正文与思考按失败事件撤回。"""
    skills = tmp_path / "skills"
    skills.mkdir()
    cfg = local_config(model_server, "partial", timeout=0.1)
    cfg = replace(
        cfg,
        skills_dir=skills,
        agent=replace(cfg.agent, llm=replace(cfg.agent.llm, max_retries=2)),
    )
    principal = ChatPrincipal("u", "c", tmp_path, tmp_path / "memory")
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2, role='tutor')
    model = build_chat_model(cfg)
    assert model is not None
    outcome: RunOutcome | None = None
    run_ctx = AgentRunContext(principal=principal, cfg=cfg)
    graph = build_tutor_agent(model, run_ctx)
    events = []
    try:
        async for item in stream_graph(
            graph, [HumanMessage(content="测试")], principal=principal, cfg=cfg,
        ):
            if isinstance(item, RunOutcome):
                outcome = item
            elif isinstance(item, StreamEvent):
                events.append((item.name, item.data))
        assert outcome is not None
        assert outcome.status == "failed" and isinstance(outcome.exception, ModelTimeoutError)
        assert model_server.attempts["partial"] == 1
        assert not model_server.target.exists()
        assert "write_file" not in outcome.tool_calls
        for kind in ("message", "thinking"):
            assert any(name == kind and data.get("reset") for name, data in events)
        assert outcome.partial_text == ""
    finally:
        await model.root_async_client.close()
        model.root_client.close()


async def test_main_model_retries_follow_llm_config(model_server: SimpleNamespace) -> None:
    """主模型响应开始前的 5xx 由统一模型层按 llm.max_retries 重试，SDK 重试保持关闭。"""
    cfg = local_config(model_server, "retry-once", timeout=5)
    cfg = replace(cfg, agent=replace(cfg.agent, llm=replace(cfg.agent.llm, max_retries=1)))
    model = build_chat_model(cfg)
    assert model is not None and model.max_retries == 0 and model.retry_limit == 1
    try:
        reply = await model.ainvoke("测试")
        assert "完成" in str(reply.content)
        assert model_server.attempts["retry-once"] == 2
    finally:
        await model.root_async_client.close()
        model.root_client.close()


def test_model_timeout_error_message() -> None:
    """模型超时提示明确可重试且不误报为整轮超时。"""
    msg, retryable = format_run_error(ModelTimeoutError("请求超时"))
    assert "模型请求超时" in msg and retryable and "本轮" not in msg


def test_format_run_error_exposes_reason_and_redacts_secrets() -> None:
    """前端报错保留原始异常类型与原因，并对敏感凭据脱敏。"""
    rate_msg, rate_retryable = format_run_error(ModelRateLimitError("429 frequency limit"))
    assert "ModelRateLimitError" in rate_msg and "429 frequency limit" in rate_msg and rate_retryable

    secret_msg, secret_retryable = format_run_error(RuntimeError("api_key=sk-secret-123 upstream broke"))
    assert "RuntimeError" in secret_msg and "upstream broke" in secret_msg
    assert "sk-secret-123" not in secret_msg and "[redacted]" in secret_msg and not secret_retryable


@pytest.mark.parametrize("section", ["llm"])
@pytest.mark.parametrize("suffix", ["/chat/completions", "/chat/completions/", "/chat/completions?x=1"])
def test_model_config_rejects_full_endpoint(
    monkeypatch: pytest.MonkeyPatch, section: str, suffix: str,
) -> None:
    """主模型与视觉模型在配置加载时拒绝会造成重复路径的完整端点。"""
    from app.core import config

    agent = {**config._RAW["agent"], section: {
        **config._RAW["agent"][section], "base_url": "https://example.test/v2" + suffix,
    }}
    monkeypatch.setattr(config, "_RAW", {**config._RAW, "agent": agent})
    with pytest.raises(ValueError, match=rf"agent\.{section}\.base_url.*API 基础地址"):
        config.load_settings()


@pytest.mark.parametrize("section", ["llm"])
@pytest.mark.parametrize("base_url", [
    "http://127.0.0.1:18080/v1", "https://example.test/v2/",
    "https://example.test/api/paas/v4/", "",
])
def test_model_config_accepts_base_url(
    monkeypatch: pytest.MonkeyPatch, section: str, base_url: str,
) -> None:
    """合法基础路径与全部留空的禁用模型配置保持原有语义。"""
    from app.core import config

    connection = {"base_url": base_url, "api_key": "test" if base_url else "",
                  "model": "test" if base_url else ""}
    agent = {**config._RAW["agent"], section: {**config._RAW["agent"][section], **connection}}
    monkeypatch.setattr(config, "_RAW", {**config._RAW, "agent": agent})
    assert getattr(config.load_settings().agent, section).base_url == base_url


@pytest.mark.parametrize("value", [0, -1, float("inf"), float("nan")])
def test_model_timeout_rejects_invalid_config(
    monkeypatch: pytest.MonkeyPatch, value: float,
) -> None:
    """非法超时在配置边界明确拒绝，避免底层静默关闭或替换保护。"""
    from app.core import config

    raw = {**config._RAW, "agent": {
        **config._RAW["agent"], "llm": {**config._RAW["agent"]["llm"], "timeout": value},
    }}
    monkeypatch.setattr(config, "_RAW", raw)
    with pytest.raises(ValueError, match="timeout"):
        config.load_settings()


@pytest.mark.parametrize("mode", ["eof", "invalidjson"])
async def test_truncated_protocol_never_commits_or_executes_tools(
    model_server: SimpleNamespace, tmp_path: Path, mode: str,
) -> None:
    """HTTP 200 后缺少完成标记或工具 JSON 非法都直接失败，不提交工具调用。"""
    from langchain_core.exceptions import ModelConnectionError

    from app.agent.runtime.model import ModelProtocolError

    skills = tmp_path / "skills"
    skills.mkdir()
    cfg = local_config(model_server, mode, timeout=1)
    cfg = replace(
        cfg,
        skills_dir=skills,
        agent=replace(cfg.agent, llm=replace(cfg.agent.llm, max_retries=2)),
    )
    principal = ChatPrincipal("u", "c", tmp_path, tmp_path / "memory")
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2, role='tutor')
    model = build_chat_model(cfg)
    outcome: RunOutcome | None = None
    run_ctx = AgentRunContext(principal=principal, cfg=cfg)
    graph = build_tutor_agent(model, run_ctx)
    try:
        async for item in stream_graph(graph, [HumanMessage(content="测试协议")],
                                       principal=principal, cfg=cfg):
            if isinstance(item, RunOutcome):
                outcome = item
        expected_exc = ModelConnectionError if mode == "eof" else ModelProtocolError
        assert outcome is not None and outcome.status == "failed"
        assert isinstance(outcome.exception, expected_exc)
        assert model_server.attempts[mode] == 1
        assert not model_server.target.exists()
        assert outcome.final_message is None and outcome.partial_text == ""
    finally:
        await model.root_async_client.close()
        model.root_client.close()


async def test_stream_retries_after_headers_before_first_packet(
    model_server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """响应头已返回但首包未到时连接中断，统一重试会重放并成功返回完整响应。"""
    monkeypatch.setattr("app.agent.runtime.model._INITIAL_RETRY_DELAY", 0.01)
    monkeypatch.setattr("app.agent.runtime.model._MAX_RETRY_DELAY", 0.01)
    cfg = local_config(model_server, "stream-drop-first", timeout=5)
    cfg = replace(cfg, agent=replace(cfg.agent, llm=replace(cfg.agent.llm, max_retries=1)))
    model = build_chat_model(cfg)
    assert model is not None
    stream_state = ModelStreamState()
    token = ACTIVE_MODEL_STREAM.set(stream_state)
    try:
        chunks = [chunk async for chunk in model.astream("测试")]
    finally:
        ACTIVE_MODEL_STREAM.reset(token)
        await model.root_async_client.close()
        model.root_client.close()
    assert "".join(str(chunk.content) for chunk in chunks) == "完成"
    assert model_server.attempts["stream-drop-first"] == 2
    assert stream_state.retries == 1


async def test_stream_replays_role_only_chunk_before_any_meaningful_output(
    model_server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """仅收到 role-only 分片后断流，没有有效产出，仍可安全重放。"""
    monkeypatch.setattr("app.agent.runtime.model._INITIAL_RETRY_DELAY", 0.01)
    monkeypatch.setattr("app.agent.runtime.model._MAX_RETRY_DELAY", 0.01)
    cfg = local_config(model_server, "role-only-close", timeout=5)
    cfg = replace(cfg, agent=replace(cfg.agent, llm=replace(cfg.agent.llm, max_retries=1)))
    model = build_chat_model(cfg)
    assert model is not None
    try:
        chunks = [chunk async for chunk in model.astream("测试")]
    finally:
        await model.root_async_client.close()
        model.root_client.close()
    assert "".join(str(chunk.content) for chunk in chunks) == "完成"
    assert model_server.attempts["role-only-close"] == 2


async def test_stream_retry_exhaustion_annotates_attempts(
    model_server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """首包前断流耗尽重试次数时明确报错，并在最终异常标注实际尝试次数。"""
    monkeypatch.setattr("app.agent.runtime.model._INITIAL_RETRY_DELAY", 0.01)
    monkeypatch.setattr("app.agent.runtime.model._MAX_RETRY_DELAY", 0.01)
    cfg = local_config(model_server, "empty-close", timeout=5)
    cfg = replace(cfg, agent=replace(cfg.agent, llm=replace(cfg.agent.llm, max_retries=2)))
    model = build_chat_model(cfg)
    assert model is not None
    try:
        with pytest.raises(ModelConnectionError) as raised:
            async for _ in model.astream("测试"):
                pass
    finally:
        await model.root_async_client.close()
        model.root_client.close()
    assert model_server.attempts["empty-close"] == 3
    assert any("attempt=3/3" in note for note in raised.value.__notes__)


async def test_stream_finish_tail_disconnect_keeps_complete_response(
    model_server: SimpleNamespace,
) -> None:
    """结束帧已到齐后仅收尾连接中断时保留完整响应，不重试也不伪造 usage。"""
    cfg = local_config(model_server, "finish-tail-drop", timeout=5)
    cfg = replace(cfg, agent=replace(cfg.agent, llm=replace(cfg.agent.llm, max_retries=2)))
    model = build_chat_model(cfg)
    assert model is not None
    try:
        chunks = [chunk async for chunk in model.astream("测试")]
    finally:
        await model.root_async_client.close()
        model.root_client.close()
    assert "".join(str(chunk.content) for chunk in chunks) == "尾部完成"
    assert model_server.attempts["finish-tail-drop"] == 1


async def test_stream_bad_request_is_not_retried(model_server: SimpleNamespace) -> None:
    """400 无效请求不属于临时传输故障，不触发模型层重试。"""
    cfg = local_config(model_server, "bad-request", timeout=5)
    cfg = replace(cfg, agent=replace(cfg.agent, llm=replace(cfg.agent.llm, max_retries=2)))
    model = build_chat_model(cfg)
    assert model is not None
    try:
        with pytest.raises(ModelInvalidRequestError):
            async for _ in model.astream("测试"):
                pass
    finally:
        await model.root_async_client.close()
        model.root_client.close()
    assert model_server.attempts["bad-request"] == 1


def test_model_layer_owns_retries_and_disables_sdk_retries() -> None:
    """模型层统一管理重试，构造时强制关闭 SDK 重试并拒绝外部开启。"""
    client = ReasoningChatOpenAI(
        model="unit-test", api_key="unit-test", base_url="http://127.0.0.1:1/v1", retry_limit=3,
    )
    assert client.max_retries == 0 and client.retry_limit == 3
    with pytest.raises(ValueError, match="agent.llm.max_retries"):
        ReasoningChatOpenAI(
            model="unit-test", api_key="unit-test", base_url="http://127.0.0.1:1/v1", max_retries=2,
        )


def test_retry_policy_classification_backoff_and_headers() -> None:
    """统一重试策略只重试临时错误，支持 Retry-After / Retry-After-Ms 与指数退避上限。"""
    policy = ModelRetryPolicy(retry_limit=3)

    def status_error(code: int) -> openai.APIStatusError:
        """构造携带指定状态码的 OpenAI 原始状态异常。"""
        request = SimpleNamespace()
        response = SimpleNamespace(status_code=code, headers={}, request=request)
        return openai.APIStatusError("status", response=response, body=None)

    for error in (
        ModelConnectionError("断连"),
        ModelTimeoutError("超时"),
        ModelRateLimitError("限流"),
        ModelAPIError("5xx"),
        TimeoutError("timeout"),
        status_error(408),
        status_error(409),
        status_error(429),
        status_error(503),
    ):
        assert policy.should_retry(error)
    for error in (
        ModelAuthenticationError("鉴权"),
        ModelInvalidRequestError("400"),
        ContextOverflowError("溢出"),
        ModelProtocolError("协议"),
        ValueError("参数"),
        status_error(400),
        status_error(401),
        status_error(403),
        status_error(404),
        status_error(422),
    ):
        assert not policy.should_retry(error)

    def header_error(headers: dict[str, str]) -> SimpleNamespace:
        """构造只带响应头的异常替身供退避测试。"""
        return SimpleNamespace(response=SimpleNamespace(headers=headers))

    assert policy.delay(1, header_error({"retry-after-ms": "1500"})) == pytest.approx(1.5)
    assert policy.delay(1, header_error({"retry-after": "2"})) == pytest.approx(2.0)
    assert policy.delay(1, header_error({"retry-after": "120"})) == pytest.approx(30.0)
    future = datetime.now(timezone.utc) + timedelta(seconds=2)
    http_date = email.utils.format_datetime(future, usegmt=True)
    assert 0 < policy.delay(1, header_error({"retry-after": http_date})) <= 2.0
    first = policy.delay(1, header_error({}))
    last = policy.delay(10, header_error({}))
    assert 0.375 <= first <= 0.5
    assert 6.0 <= last <= 8.0


async def test_vision_respects_retry_after_header_on_429(
    review: BaseTool,
    model_server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实 SDK 遵循 HTTP 429 的 Retry-After，工具不再自行维护冷却窗口。"""
    import time

    vision_cfg = replace(
        settings.agent.vision,
        model="vision-retry",
    )
    monkeypatch.setattr("app.agent.tools.vision.settings", replace(
        settings,
        agent=replace(
            settings.agent,
            llm=replace(settings.agent.llm, max_retries=1, base_url=model_server.url, api_key="test-only"),
            vision=vision_cfg,
        ),
    ))
    model, _ = get_vision_client()
    started = time.monotonic()
    try:
        assert await review.ainvoke({
            "image_url": "https://example.test/image.png", "prompt": "分析图片",
        }) == "完成"
    finally:
        await model.root_async_client.close()
    assert model_server.attempts["vision-retry"] == 2
    assert time.monotonic() - started >= 0.05


async def test_transport_timeout_and_rotation_on_connection_error(
    model_server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """长读超时配短建连超时；连接故障会轮换并关闭旧连接池，503 仅重试不重建健康连接池。"""
    monkeypatch.setattr("app.agent.runtime.model._INITIAL_RETRY_DELAY", 0.01)
    monkeypatch.setattr("app.agent.runtime.model._MAX_RETRY_DELAY", 0.01)

    cfg = local_config(model_server, "stream-drop-first", timeout=300.0)
    cfg = replace(cfg, agent=replace(cfg.agent, llm=replace(cfg.agent.llm, max_retries=1)))
    model = build_chat_model(cfg)
    assert model is not None
    assert model.request_timeout.read == 300.0
    assert model.request_timeout.connect == 15.0

    initial_client = model.root_async_client._client
    try:
        chunks = [chunk async for chunk in model.astream("测试")]
    finally:
        await model.root_async_client.close()
        model.root_client.close()
    assert "".join(str(chunk.content) for chunk in chunks) == "完成"
    assert model.root_async_client._client is not initial_client
    assert initial_client.is_closed

    status_cfg = local_config(model_server, "retry-once", timeout=5.0)
    status_cfg = replace(
        status_cfg, agent=replace(status_cfg.agent, llm=replace(status_cfg.agent.llm, max_retries=1)),
    )
    status_model = build_chat_model(status_cfg)
    assert status_model is not None
    assert status_model.request_timeout.connect == 5.0
    healthy_client = status_model.root_async_client._client
    try:
        chunks = [chunk async for chunk in status_model.astream("测试")]
    finally:
        await status_model.root_async_client.close()
        status_model.root_client.close()
    assert "".join(str(chunk.content) for chunk in chunks) == "完成"
    assert status_model.root_async_client._client is healthy_client


async def test_transport_rotates_on_proxy_change_without_closing_inflight(
    model_server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """系统代理变更会触发自动轮换，且在途流未结束前不会提前关闭旧 HTTP 客户端。"""
    proxies: list[tuple[tuple[str, str], ...]] = [()]
    monkeypatch.setattr("app.agent.runtime.model._proxy_snapshot", lambda: proxies[0])

    cfg = local_config(model_server, "complete", timeout=5.0)
    model = build_chat_model(cfg)
    assert model is not None
    manager = model.transport_manager
    assert manager is not None
    first_client = model.root_async_client._client

    try:
        # 模拟一条在途流持有旧连接池期间发生系统代理切换。
        active_lease = await manager.acquire(model.root_async_client)
        assert active_lease.client is first_client
        proxies[0] = (("https", "http://127.0.0.1:7890"),)
        next_lease = await manager.acquire(model.root_async_client)
        assert next_lease.client is not first_client
        assert model.root_async_client._client is next_lease.client
        # 旧连接池仍有在途借用，绝不能提前关闭打断正在进行的流。
        assert not first_client.is_closed
        await manager.release(active_lease)
        assert first_client.is_closed
        await manager.release(next_lease)
    finally:
        await model.root_async_client.close()
        model.root_client.close()

async def test_physical_requests_share_run_id_generate_unique_call_ids_and_validate_echo(
    model_server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同一 Run 的重试请求共享 X-Run-ID、每次生成新 X-Call-ID，并校验回显响应头。"""
    import re

    from app.agent.runtime.model_gate import ACTIVE_RUN_ID

    cfg = local_config(model_server, "retry-once", timeout=5)
    cfg = replace(cfg, agent=replace(cfg.agent, llm=replace(cfg.agent.llm, max_retries=1)))
    model = build_chat_model(cfg)
    assert model is not None
    token = ACTIVE_RUN_ID.set("run-header-retry")
    try:
        reply = await model.ainvoke("测试")
    finally:
        ACTIVE_RUN_ID.reset(token)
        await model.root_async_client.close()
        model.root_client.close()
    assert str(reply.content) == "完成"
    records = model_server.correlation
    assert len(records) == 2
    assert [item["x-run-id"] for item in records] == ["run-header-retry", "run-header-retry"]
    call_ids = [item["x-call-id"] for item in records]
    assert all(isinstance(call_id, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", call_id) for call_id in call_ids)
    assert len(set(call_ids)) == 2
    assert reply.response_metadata["call_id"] == call_ids[-1]


async def test_run_headers_cover_tutor_subagents_summary_and_vision_and_usage_call_ids(
    model_server: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """一个 Run 内 Tutor/Explorer/Worker/摘要/视觉请求共享 X-Run-ID 且 X-Call-ID 唯一并关联 Usage。"""
    import re

    from app.agent.runtime.contracts import AgentRunContext, RunOutcome
    from app.agent.runtime.model_gate import ACTIVE_RUN_ID

    cfg = local_config(model_server, "multi-role", timeout=5)
    skills = tmp_path / "skills"
    skills.mkdir()
    cfg = replace(
        cfg,
        skills_dir=skills,
        agent=replace(cfg.agent, vision=replace(cfg.agent.vision, model="multi-role", timeout=5)),
    )
    monkeypatch.setattr("app.agent.tools.vision.settings", cfg)
    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    principal.workspace_dir.mkdir(parents=True)
    principal.memory_dir.mkdir(parents=True)
    (principal.memory_dir / "AGENTS.md").write_text("学习者", encoding="utf-8")
    model = build_chat_model(cfg)
    assert model is not None
    history = [
        HumanMessage(content="历史约束" * 10000),
        AIMessage(content="已确认"),
        HumanMessage(content="并行分析并检查图片"),
    ]
    token = ACTIVE_RUN_ID.set("run-multi-role")
    outcome: RunOutcome | None = None
    events = []
    try:
        graph = build_tutor_agent(model, AgentRunContext(principal=principal, cfg=cfg))
        async for item in stream_graph(graph, history, principal=principal, cfg=cfg):
            if isinstance(item, RunOutcome):
                outcome = item
            elif isinstance(item, StreamEvent):
                events.append((item.name, item.data))
    finally:
        ACTIVE_RUN_ID.reset(token)
        await model.root_async_client.close()
        model.root_client.close()
    assert outcome is not None and outcome.status == "completed"
    assert outcome.final_message is not None and "主代理汇总完成" in str(outcome.final_message.content)
    assert any(
        name == "progress" and data.get("phase") == "summary" and data.get("state") == "completed"
        for name, data in events
    )
    records = model_server.correlation
    assert len(records) >= 6
    assert [item["x-run-id"] for item in records] == ["run-multi-role"] * len(records)
    call_ids = [item["x-call-id"] for item in records]
    assert all(isinstance(call_id, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", call_id) for call_id in call_ids)
    assert len(set(call_ids)) == len(call_ids)
    usage_events = [data for name, data in events if name == "usage"]
    assert {data["agent"] for data in usage_events} >= {"tutor_summary", "tutor", "explorer", "worker", "vision"}
    usage_call_ids = [data["call_id"] for data in usage_events]
    assert set(usage_call_ids) <= set(call_ids)
    assert len(set(usage_call_ids)) == len(usage_call_ids)


async def test_mismatched_modelgate_response_headers_raise_protocol_error() -> None:
    """ModelGate 回显的关联头与请求不一致时显式协议失败。"""
    import httpx2

    from app.agent.runtime.model import ModelProtocolError, _verify_model_gate_response_headers

    request = httpx2.Request("POST", "http://gateway.test/v1/chat/completions", headers={
        "X-Run-ID": "run-1", "X-Call-ID": "call-1",
    })
    matching = httpx2.Response(200, request=request, headers={
        "X-Run-ID": "run-1", "X-Call-ID": "call-1",
    })
    await _verify_model_gate_response_headers(matching)
    for header, value in (("X-Call-ID", "call-2"), ("X-Run-ID", "run-2")):
        headers = {"X-Run-ID": "run-1", "X-Call-ID": "call-1", header: value}
        mismatched = httpx2.Response(200, request=request, headers=headers)
        with pytest.raises(ModelProtocolError, match=header):
            await _verify_model_gate_response_headers(mismatched)
    missing = httpx2.Response(200, request=request, headers={"X-Run-ID": "run-1"})
    with pytest.raises(ModelProtocolError, match="X-Call-ID"):
        await _verify_model_gate_response_headers(missing)
