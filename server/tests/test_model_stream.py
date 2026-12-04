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
import pytest_asyncio
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from langchain_core.exceptions import ModelAPIError, ModelRateLimitError, ModelTimeoutError
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from app.chat.agent import AgentRunContext
from app.chat.agent.tutor import build_tutor_agent
from app.chat.attachments import pipeline
from app.chat.tools.vision import get_vision_client
from app.chat.model import build_chat_model, configure_model_thinking
from app.chat.schemas import RunResult
from app.chat.stream import format_run_error, stream_graph
from app.chat.tools.vision import review
from langchain_core.tools import ToolException
from app.chat.workspace import ChatPrincipal, build_backend
from app.config import AppSettings, settings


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
@pytest.mark.parametrize("provider", ["deepseek", "spark", "minimax"])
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
    disabled = (
        {"chat_template_kwargs": {"thinking_mode": "disabled"}}
        if provider == "minimax" else {"thinking": {"type": "disabled"}}
    )
    assert base.extra_body == disabled
    await client.bind(max_tokens=137).ainvoke("测试")
    payload = model_server.requests[-1]
    if provider == "minimax":
        expected = {"thinking_mode": "enabled", "reasoning_effort": "high"} if thinking else {"thinking_mode": "disabled"}
        assert payload["chat_template_kwargs"] == expected
        assert "thinking" not in payload and payload["top_p"] == 0.95
    else:
        assert payload["thinking"] == ({"type": "enabled"} if thinking else {"type": "disabled"})
    assert payload.get("max_completion_tokens", payload.get("max_tokens")) == 137


async def test_planner_wire_parameters_follow_config(
    model_server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """规划请求使用配置的生成参数，并固定关闭思考。"""
    cfg = local_config(model_server, "planner", timeout=5)
    cfg = replace(cfg, agent=replace(cfg.agent, llm=replace(
        cfg.agent.llm, provider="llamacpp",
        reasoning_effort="low", temperature=0.63, max_output_tokens=137,
    )))
    monkeypatch.setattr(pipeline, "build_chat_model", build_chat_model)
    base = build_chat_model(cfg)
    plan = await pipeline.plan_document_search(
        cfg, filename="并发.md", question="并发", doc_map="[C1] 并发", chunk_count=1,
    )
    assert plan.keywords == ("并发",) and plan.chunk_ids == (1,)
    payload = model_server.requests[-1]
    assert payload["temperature"] == 0.63
    assert payload.get("max_completion_tokens", payload.get("max_tokens")) == 137
    assert payload["reasoning_effort"] == "none"
    assert build_chat_model(cfg) is base
    assert base.extra_body == {"reasoning_effort": "none"}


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
    result = RunResult()
    graph = build_tutor_agent(model, AgentRunContext(principal, result, cfg))
    history = [HumanMessage(content="历史约束" * 10000), AIMessage(content="已确认"),
               HumanMessage(content="继续")]
    async for _ in stream_graph(graph, history, result, principal=principal, cfg=cfg):
        pass
    assert result.final_message.content == "完成"
    assert result.context_messages[0].additional_kwargs["lc_source"] == "summarization"
    summary_request, main_request = model_server.requests
    assert summary_request["thinking"]["type"] == "disabled"
    assert main_request["thinking"]["type"] == ("enabled" if main_thinking else "disabled")
    for payload in model_server.requests:
        assert payload["temperature"] == 0.71
        assert payload.get("max_completion_tokens", payload.get("max_tokens")) == 257
    assert base.extra_body == {"thinking": {"type": "disabled"}}


async def test_vision_wire_parameters_follow_config(
    model_server: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """图片分析和审核共享客户端，真实请求使用配置中的视觉生成参数。"""
    vision_cfg = replace(
        settings.agent.vision, base_url=model_server.url, api_key="test-only", model="complete",
        temperature=0.57, max_tokens=79, timeout=0.5, max_retries=0,
        top_p=0.81, seed=7,
    )
    monkeypatch.setattr("app.chat.tools.vision.settings", replace(
        settings, agent=replace(settings.agent, vision=vision_cfg),
    ))
    assert get_vision_client.cache_info().currsize == 0
    client, semaphore = get_vision_client()
    assert get_vision_client() == (client, semaphore)
    try:
        assert await review.ainvoke({"image_url": "data:image/png;base64,aW1hZ2U=", "prompt": "分析图片"}) == "完成"
        image = tmp_path / "image.png"
        image.write_bytes(b"image")
        assert await review.ainvoke({"image_url": str(image), "prompt": "审核"}) == "完成"
    finally:
        await client.root_async_client.close()
    assert len(model_server.requests) == 2
    assert model_server.headers == ["Bearer test-only", "Bearer test-only"]
    for payload in model_server.requests:
        assert payload["temperature"] == 0.57
        assert payload.get("max_tokens", payload.get("max_completion_tokens")) == 79
        assert payload["top_p"] == 0.81 and payload["seed"] == 7
        assert payload["model"] == "complete" and payload["stream"] is False
        assert payload["messages"][-1]["content"][1] == {
            "type": "image_url", "image_url": {"url": "data:image/png;base64,aW1hZ2U="},
        }


async def test_vision_retries_http_rate_limit(
    model_server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """OpenAI 兼容服务返回限流时，遵循应用配置重试并返回图片分析正文。"""
    vision_cfg = replace(
        settings.agent.vision, base_url=model_server.url, api_key="test-only", model="vision-retry",
        timeout=1.0, max_retries=1,
    )
    monkeypatch.setattr("app.chat.tools.vision.settings", replace(
        settings, agent=replace(settings.agent, vision=vision_cfg),
    ))
    client, semaphore = get_vision_client()
    try:
        assert await review.ainvoke({"image_url": "data:image/png;base64,aW1hZ2U=", "prompt": "分析图片"}) == "完成"
    finally:
        await client.root_async_client.close()
    assert model_server.attempts["vision-retry"] == 2


@pytest.mark.parametrize("mode", ["native", "text", "unsupported-image"])
async def test_image_request_and_history_use_one_message_path(
    model_server: SimpleNamespace, tmp_path: Path, mode: str,
) -> None:
    """真实请求按 3 态能力自适应携图，历史保持引用，不支持图片时自动缓存并降级为工具提示。"""
    from app.chat.model import get_image_capability, set_image_capability

    cfg = local_config(
        model_server,
        "unsupported-image" if mode == "unsupported-image" else "complete",
        timeout=5,
    )
    skills = tmp_path / "skills"
    skills.mkdir()
    cfg = replace(cfg, skills_dir=skills)
    if mode == "text":
        set_image_capability(cfg.agent.llm, "unsupported")
    elif mode == "native":
        set_image_capability(cfg.agent.llm, "supported")

    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    principal.workspace_dir.mkdir()
    image = b"test-image"
    (principal.workspace_dir / "image.png").write_bytes(image)
    message = HumanMessage(content="分析图片", additional_kwargs={"attachment_refs": [{
        "attachment_id": "img_001",
        "filename": "image.png",
        "stored": "image.png",
        "mime": "image/png",
        "sha256": hashlib.sha256(image).hexdigest(),
    }]})
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2, role='tutor')
    result = RunResult()
    graph = build_tutor_agent(build_chat_model(cfg), AgentRunContext(principal, result, cfg))

    async for _ in stream_graph(graph, [message], result, principal=principal, cfg=cfg):
        pass

    if mode == "unsupported-image":
        # 首轮探测被 400 拒绝后缓存为 unsupported，并立即降级为文本引用完成响应。
        assert len(model_server.requests) == 2
        assert get_image_capability(cfg.agent.llm) == "unsupported"
        assert result.final_message.content == "已按视觉工具路径完成"
        first_content = model_server.requests[0]["messages"][-1]["content"]
        second_content = model_server.requests[1]["messages"][-1]["content"]
        assert any(b["type"] == "image_url" for b in first_content)
        assert not any(isinstance(b, dict) and b.get("type") == "image_url" for b in second_content)
        assert "review" in json.dumps(second_content, ensure_ascii=False)
    else:
        assert len(model_server.requests) == 1
        assert result.final_message.content == "完成"
        content = model_server.requests[0]["messages"][-1]["content"]
        image_blocks = [block for block in content if block["type"] == "image_url"]
        assert bool(image_blocks) is (mode == "native")
        if image_blocks:
            assert image_blocks[0]["image_url"]["url"].startswith("data:image/png;base64,")
        else:
            assert "review" in json.dumps(content, ensure_ascii=False)

    saved = result.context_messages[0]
    assert saved.content == message.content and saved.additional_kwargs["attachment_refs"]
    assert message.content == "分析图片" and message.additional_kwargs["attachment_refs"]


async def test_vision_wire_timeout_uses_config(
    model_server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """视觉请求使用配置中的短超时且关闭额外重试，不等待服务端延迟结束。"""
    vision_cfg = replace(
        settings.agent.vision, base_url=model_server.url, api_key="test-only", model="headers",
        timeout=0.05, max_retries=0,
    )
    monkeypatch.setattr("app.chat.tools.vision.settings", replace(
        settings, agent=replace(settings.agent, vision=vision_cfg),
    ))
    client, semaphore = get_vision_client()
    try:
        with pytest.raises(ToolException, match="视觉模型暂时不可用") as raised:
            await review.ainvoke({"image_url": "data:image/png;base64,aW1hZ2U=", "prompt": "分析图片"})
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
    await client.ainvoke([*history, HumanMessage(content="新问题")])
    assert not {field, other_field}.intersection(model_server.requests[-1]["messages"][1])
    other = build_chat_model(local_config(model_server, "complete", timeout=5))
    assert other is not None
    await other.ainvoke(history)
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
            assert getattr(caught.value, "chunks_received", None) == 1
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
    model_server: SimpleNamespace, tmp_path: Path, mode: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实生产图只重试一次，失败参数不落盘，下一次尝试撤回旧正文与思考。"""
    from app.chat.middleware import trace

    logs: list[str] = []

    def capture(self: Any, action: str, detail: str = "", **kwargs: Any) -> None:
        """收集尝试编号，不记录请求正文。"""
        logs.append(action + " " + detail)

    monkeypatch.setattr(trace._TraceEmitter, "log", capture)
    skills = tmp_path / "skills"
    skills.mkdir()
    cfg = replace(local_config(model_server, mode, timeout=0.1), skills_dir=skills)
    principal = ChatPrincipal("u", "c", tmp_path, tmp_path / "memory")
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2, role='tutor')
    model = build_chat_model(cfg)
    assert model is not None
    result = RunResult()
    run_ctx = AgentRunContext(principal=principal, result=result, cfg=cfg)
    graph = build_tutor_agent(model, run_ctx)
    events = []
    try:
        try:
            async for event in stream_graph(
                graph, [HumanMessage(content="测试")], result, principal=principal, cfg=cfg,
            ):
                events.append(event)
        except ModelTimeoutError:
            assert mode == "partial"
        else:
            assert mode == "retry" and result.final_message.content == "完成"
        assert model_server.attempts[mode] == 2
        assert result.model_calls == 2
        assert not model_server.target.exists()
        assert "write_file" not in result.tool_calls
        assert any("attempt=2" in line for line in logs)
        for kind in ("message", "thinking"):
            assert any(name == kind and data.get("reset") for name, data in events)
        assert all(not message.tool_calls for message in result.transcript)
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
    from app import config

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
    from app import config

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
    from app import config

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

    from app.chat.model import ModelProtocolError

    skills = tmp_path / "skills"
    skills.mkdir()
    cfg = replace(local_config(model_server, mode, timeout=1), skills_dir=skills)
    principal = ChatPrincipal("u", "c", tmp_path, tmp_path / "memory")
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2, role='tutor')
    model = build_chat_model(cfg)
    result = RunResult()
    run_ctx = AgentRunContext(principal=principal, result=result, cfg=cfg)
    graph = build_tutor_agent(model, run_ctx)
    try:
        with pytest.raises(ModelConnectionError if mode == "eof" else ModelProtocolError):
            async for _ in stream_graph(graph, [HumanMessage(content="测试协议")], result,
                                        principal=principal, cfg=cfg):
                pass
        assert model_server.attempts[mode] == (2 if mode == "eof" else 1)
        assert not model_server.target.exists()
        assert result.final_message is None and not result.transcript
    finally:
        await model.root_async_client.close()
        model.root_client.close()


def test_runtime_config_uses_spark_main_and_minimax_vision_without_input_modalities(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """实际配置保持 Spark X2.6 主模型 + NVIDIA MiniMax 视觉模型，并拒绝废弃的 input_modalities。"""
    from app import config

    assert settings.agent.llm.provider == "spark"
    assert settings.agent.llm.model == "spark-x2.6"
    assert settings.agent.vision.provider == "openai"
    assert settings.agent.vision.model == "minimaxai/minimax-m3.1-flash"
    assert not hasattr(settings.agent.llm, "input_modalities")

    bad_raw = {
        **config._RAW,
        "agent": {
            **config._RAW["agent"],
            "llm": {**config._RAW["agent"]["llm"], "input_modalities": ["text"]},
        },
    }
    monkeypatch.setattr(config, "_RAW", bad_raw)
    with pytest.raises(ValueError, match="input_modalities"):
        config.load_settings()


def test_non_capability_errors_never_mark_model_unsupported() -> None:
    """429、500、超时、网络错误、鉴权失败、413 与图片格式错误绝不误判为不支持图片。"""
    import httpx
    import openai
    from langchain_core.exceptions import ModelConnectionError, ModelRateLimitError, ModelTimeoutError
    from app.chat.model import is_unsupported_image_error

    req = httpx.Request("POST", "https://api.example.test/v1/chat/completions")
    for exc in (
        ModelRateLimitError("429 rate limit"),
        ModelTimeoutError("request timeout"),
        ModelConnectionError("connection failed"),
        openai.AuthenticationError("invalid api key", response=httpx.Response(401, request=req), body=None),
        openai.PermissionDeniedError("permission denied", response=httpx.Response(403, request=req), body=None),
        openai.InternalServerError("image input is not supported", response=httpx.Response(500, request=req), body=None),
        ModelAPIError("invalid image format or corrupt image"),
        ModelAPIError("payload too large"),
    ):
        assert is_unsupported_image_error(exc) is False

    bad_req = openai.BadRequestError(
        "image_url is not supported by this model",
        response=httpx.Response(400, request=req),
        body=None,
    )
    assert is_unsupported_image_error(bad_req) is True


async def test_vision_respects_retry_after_header_on_429(
    model_server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实 SDK 遵循 HTTP 429 的 Retry-After，工具不再自行维护冷却窗口。"""
    import time

    vision_cfg = replace(
        settings.agent.vision, base_url=model_server.url, api_key="test-only",
        model="vision-retry", max_retries=1,
    )
    monkeypatch.setattr("app.chat.tools.vision.settings", replace(
        settings, agent=replace(settings.agent, vision=vision_cfg),
    ))
    model, _ = get_vision_client()
    started = time.monotonic()
    try:
        assert await review.ainvoke({
            "image_url": "data:image/png;base64,aW1hZ2U=", "prompt": "分析图片",
        }) == "完成"
    finally:
        await model.root_async_client.close()
    assert model_server.attempts["vision-retry"] == 2
    assert time.monotonic() - started >= 0.05
