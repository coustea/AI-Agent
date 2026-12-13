"""真实本地 HTTP 流的总时限、停流、取消与工具调用原子性回归。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import socket
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from langchain_core.tools import BaseTool
import pytest_asyncio
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from langchain_core.exceptions import ModelAPIError, ModelRateLimitError, ModelTimeoutError
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from app.agent.runtime.contracts import AgentRunContext, ChatPrincipal, RunOutcome, StreamEvent
from app.agent.roles.tutor import build_tutor_agent
from app.agent.tools.vision import get_vision_client
from app.agent.runtime.model import build_chat_model, configure_model_thinking
from app.agent.harness.context.images import TURN_ATTACHMENT_STATE, TurnAttachmentState
from app.agent.harness.context.messages import snapshot_messages
from app.agent.runtime.errors import format_run_error
from app.agent.runtime.stream import stream_graph
from langchain_core.tools import ToolException
from app.agent.runtime.contracts import ChatPrincipal
from app.agent.runtime.backend import build_backend
from app.core.config import AppSettings, settings


@pytest_asyncio.fixture
async def model_server(tmp_path: Path) -> AsyncIterator[SimpleNamespace]:
    """提供可控 OpenAI 流式端点，并记录请求及断连，完全不访问供应商。"""
    app = FastAPI()
    state = SimpleNamespace(attempts={}, closed={}, requests=[], headers=[], target=tmp_path / "must-not-exist.txt")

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
        if not payload.get("stream") and mode in {"complete", "vision-retry"}:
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

            try:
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
                if mode == "complete" or mode == "unsupported-image" or mode == "retry" and attempt > 1:
                    text = "已按视觉工具路径完成" if mode == "unsupported-image" else "完成"
                    yield frame({"role": "assistant", "content": text})
                    yield frame({}, "stop")
                    yield "data: [DONE]\n\n"
                    return
                delta: dict[str, Any] = {"role": "assistant", "content": "未完成正文"}
                if mode in {"retry", "partial", "eof", "invalidjson"}:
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
    llm = replace(
        settings.agent.llm, provider="llamacpp", api_key="test-only", base_url=server.url, model=mode,
        timeout=timeout, max_output_tokens=2048,
    )
    return replace(settings, agent=replace(settings.agent, llm=llm,
        execution=replace(settings.agent.execution, model_retries=1),
        context=replace(settings.agent.context, context_window=32768)))


@pytest.mark.parametrize("thinking", [False, True])
@pytest.mark.parametrize("provider", ["deepseek", "nvidia", "minimax"])
@pytest.mark.parametrize("api_path", ["/v1", "/v2/"])
async def test_model_wire_parameters(
    model_server: SimpleNamespace, thinking: bool, provider: str, api_path: str,
) -> None:
    """从实际 HTTP 请求核对思考参数的顶层覆盖和子任务输出上限。"""
    cfg = local_config(model_server, "complete", timeout=5)
    cfg = replace(cfg, agent=replace(cfg.agent, llm=replace(
        cfg.agent.llm, provider=provider,
        top_p=0.95 if provider == "minimax" else None,
        base_url=model_server.url.removesuffix("/v1") + api_path,
    )))
    base = build_chat_model(cfg)
    assert base is not None
    assert build_chat_model(replace(cfg)) is base
    assert build_chat_model(replace(
        cfg, agent=replace(cfg.agent, llm=replace(cfg.agent.llm, temperature=0.61)),
    )) is not base
    client = configure_model_thinking(base, cfg, enable_thinking=thinking)
    assert client is not base
    assert client.client is base.client and client.async_client is base.async_client
    disabled = {
        "minimax": {"chat_template_kwargs": {"thinking_mode": "disabled"}},
        "nvidia": {"chat_template_kwargs": {"enable_thinking": False}},
        "deepseek": {"thinking": {"type": "disabled"}},
    }[provider]
    assert base.extra_body == disabled
    await client.bind(max_tokens=137).ainvoke("测试")
    payload = model_server.requests[-1]
    if provider == "minimax":
        expected = {"thinking_mode": "enabled", "reasoning_effort": "high"} if thinking else {"thinking_mode": "disabled"}
        assert payload["chat_template_kwargs"] == expected
        assert "thinking" not in payload and payload["top_p"] == 0.95
    elif provider == "nvidia":
        assert payload["chat_template_kwargs"] == {"enable_thinking": thinking}
        assert "thinking" not in payload
    else:
        assert payload["thinking"] == ({"type": "enabled"} if thinking else {"type": "disabled"})
    assert payload.get("max_completion_tokens", payload.get("max_tokens")) == 137


@pytest.mark.parametrize("main_thinking", [False, True])
async def test_summary_wire_parameters_follow_config(
    model_server: SimpleNamespace, tmp_path: Path, main_thinking: bool,
) -> None:
    """真实摘要请求固定关闭思考，主对话仍遵循本轮思考开关。"""
    cfg = local_config(model_server, "complete", timeout=5)
    skills = tmp_path / "skills"
    skills.mkdir()
    cfg = replace(cfg, skills_dir=skills, agent=replace(cfg.agent, llm=replace(
        cfg.agent.llm, provider="deepseek",
        temperature=0.71, max_output_tokens=257,
    )))
    base = build_chat_model(cfg)
    model = configure_model_thinking(base, cfg, enable_thinking=main_thinking)
    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2, role='tutor')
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
    assert summary_request["thinking"]["type"] == "disabled"
    assert main_request["thinking"]["type"] == ("enabled" if main_thinking else "disabled")
    for payload in model_server.requests:
        assert payload["temperature"] == 0.71
        assert payload.get("max_completion_tokens", payload.get("max_tokens")) == 257
    assert base.extra_body == {"thinking": {"type": "disabled"}}


async def test_vision_wire_parameters_follow_config(
    review: BaseTool,
    model_server: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """图片分析和审核共享客户端，真实请求使用配置中的视觉生成参数。"""
    vision_cfg = replace(
        settings.agent.vision, base_url=model_server.url, api_key="test-only", model="complete",
        temperature=0.57, max_tokens=79, timeout=0.5, max_retries=0,
        top_p=0.81, seed=7,
    )
    monkeypatch.setattr("app.agent.tools.vision.settings", replace(
        settings, agent=replace(settings.agent, vision=vision_cfg),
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
        assert payload.get("max_tokens", payload.get("max_completion_tokens")) == 79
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
        settings.agent.vision, base_url=model_server.url, api_key="test-only", model="vision-retry",
        timeout=1.0, max_retries=1,
    )
    monkeypatch.setattr("app.agent.tools.vision.settings", replace(
        settings, agent=replace(settings.agent, vision=vision_cfg),
    ))
    client, semaphore = get_vision_client()
    try:
        assert await review.ainvoke({"image_url": "https://example.test/image.png", "prompt": "分析图片"}) == "完成"
    finally:
        await client.root_async_client.close()
    assert model_server.attempts["vision-retry"] == 2


@pytest.mark.parametrize("mode", ["native", "text"])
async def test_image_request_and_history_use_one_message_path(
    model_server: SimpleNamespace, tmp_path: Path, mode: str,
) -> None:
    """真实请求按模型配置携图，内部快照仅保留路径和元数据。"""
    cfg = local_config(model_server, "complete", timeout=5)
    skills = tmp_path / "skills"
    skills.mkdir()
    cfg = replace(cfg, skills_dir=skills,
                  agent=replace(cfg.agent, llm=replace(cfg.agent.llm, image_inputs=mode == "native")))

    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    principal.workspace_dir.mkdir()
    image = b"test-image"
    (principal.workspace_dir / "image.png").write_bytes(image)
    message = HumanMessage(content=[{"type": "text", "text": "分析图片"},
        {"type": "image", "url": "/image.png", "mime_type": "image/png", "extras": {
        "attachment_id": "img_001",
        "filename": "image.png",
        "stored": "image.png",
        "mime": "image/png",
        "sha256": hashlib.sha256(image).hexdigest(), "kind": "image",
    }}])
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2, role='tutor')
    outcome: RunOutcome | None = None
    graph = build_tutor_agent(build_chat_model(cfg), AgentRunContext(principal, cfg))

    history = snapshot_messages([message, AIMessage(content="历史图片已经分析")])
    async for item in stream_graph(graph, [*history, message], principal=principal, cfg=cfg):
        if isinstance(item, RunOutcome):
            outcome = item

    assert len(model_server.requests) == 1
    assert outcome is not None and outcome.final_message.content == "完成"
    content = model_server.requests[0]["messages"][-1]["content"]
    image_blocks = [block for block in content if block["type"] == "image_url"]
    assert bool(image_blocks) is (mode == "native")
    if image_blocks:
        assert image_blocks[0]["image_url"]["url"].startswith("data:image/png;base64,")
    else:
        assert "/image.png" in json.dumps(content, ensure_ascii=False)
    assert "extras" not in json.dumps(content)
    old = model_server.requests[0]["messages"][1]["content"]
    assert all(block["type"] == "text" for block in old)
    assert outcome.snapshot is not None
    saved = outcome.snapshot.messages[2]
    assert saved.content == snapshot_messages([message])[0].content
    assert saved.content[1]["extras"]["stored"] == "image.png"
    assert "base64" not in json.dumps(saved.content)


async def test_vision_wire_timeout_uses_config(
    review: BaseTool,
    model_server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """视觉请求使用配置中的短超时且关闭额外重试，不等待服务端延迟结束。"""
    vision_cfg = replace(
        settings.agent.vision, base_url=model_server.url, api_key="test-only", model="headers",
        timeout=0.05, max_retries=0,
    )
    monkeypatch.setattr("app.agent.tools.vision.settings", replace(
        settings, agent=replace(settings.agent, vision=vision_cfg),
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
    client = configure_model_thinking(build_chat_model(cfg), cfg, enable_thinking=True)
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


@pytest.mark.parametrize("mode", ["retry", "partial"])
async def test_production_retry_never_executes_partial_tool_arguments(
    model_server: SimpleNamespace, tmp_path: Path, mode: str,
) -> None:
    """真实生产图只重试一次，失败参数不落盘，下一次尝试撤回旧正文与思考。"""
    skills = tmp_path / "skills"
    skills.mkdir()
    cfg = replace(local_config(model_server, mode, timeout=0.1), skills_dir=skills)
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
        if mode == "partial":
            assert outcome.status == "failed" and isinstance(outcome.exception, ModelTimeoutError)
        else:
            assert outcome.status == "completed" and outcome.final_message is not None
            assert outcome.final_message.content == "完成"
        assert model_server.attempts[mode] == 2
        assert outcome is not None and outcome.model_calls == 2
        assert not model_server.target.exists()
        assert "write_file" not in outcome.tool_calls
        assert any(name == "progress" and data.get("phase") == "model"
                   and data.get("attempt") == 2 for name, data in events)
        for kind in ("message", "thinking"):
            assert any(name == kind and data.get("reset") for name, data in events)
        assert outcome.partial_text == ""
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


@pytest.mark.parametrize("section", ["llm", "vision"])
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


@pytest.mark.parametrize("section", ["llm", "vision"])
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
    """HTTP 200 后缺少完成标记可有限重试，完整结束但 JSON 非法则直接失败。"""
    from langchain_core.exceptions import ModelConnectionError

    from app.agent.runtime.model import ModelProtocolError

    skills = tmp_path / "skills"
    skills.mkdir()
    cfg = replace(local_config(model_server, mode, timeout=1), skills_dir=skills)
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
        assert model_server.attempts[mode] == (2 if mode == "eof" else 1)
        assert not model_server.target.exists()
        assert outcome.final_message is None and outcome.partial_text == ""
    finally:
        await model.root_async_client.close()
        model.root_client.close()


async def test_vision_respects_retry_after_header_on_429(
    review: BaseTool,
    model_server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实 SDK 遵循 HTTP 429 的 Retry-After，工具不再自行维护冷却窗口。"""
    import time

    vision_cfg = replace(
        settings.agent.vision, base_url=model_server.url, api_key="test-only",
        model="vision-retry", max_retries=1,
    )
    monkeypatch.setattr("app.agent.tools.vision.settings", replace(
        settings, agent=replace(settings.agent, vision=vision_cfg),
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
