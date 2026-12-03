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
from langchain_core.exceptions import ModelTimeoutError
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from app.chat.agent import AgentRunContext
from app.chat.agent.tutor import build_tutor_agent
from app.chat.attachments import pipeline
from app.chat.attachments.vision import get_vision_client
from app.chat.model import ModelCapabilityError, build_chat_model, configure_model_thinking
from app.chat.schemas import RunResult
from app.chat.stream import format_run_error, stream_graph
from app.chat.tools import vision as vision_tools
from app.chat.tools.vision import review
from app.chat.workspace import ChatPrincipal, build_backend
from app.config import AppSettings, settings


@pytest_asyncio.fixture
async def model_server(tmp_path: Path) -> AsyncIterator[SimpleNamespace]:
    """提供可控 OpenAI 流式端点，并记录请求及断连，完全不访问供应商。"""
    app = FastAPI()
    state = SimpleNamespace(attempts={}, closed={}, requests=[], target=tmp_path / "must-not-exist.txt")

    @app.post("/v1/chat/completions")
    async def completions(request: Request) -> Response:
        """按模型名选择连续出包、停流、残缺工具参数或正常完成场景。"""
        payload = await request.json()
        state.requests.append(payload)
        mode = payload["model"]
        state.attempts[mode] = state.attempts.get(mode, 0) + 1
        attempt = state.attempts[mode]
        if mode == "unsupported-image":
            return JSONResponse(status_code=500, content={"error": {
                "message": "image input is not supported - hint: you may need to provide the mmproj",
                "type": "server_error",
            }})
        if not payload.get("stream") and mode == "complete":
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
                if mode == "complete" or mode == "retry" and attempt > 1:
                    yield frame({"role": "assistant", "content": "完成"})
                    yield frame({}, "stop")
                    yield "data: [DONE]\n\n"
                    return
                delta: dict[str, Any] = {"role": "assistant", "content": "未完成正文"}
                if mode == "noindex" and attempt > 1:
                    yield frame({"role": "assistant", "content": "已写入文件"})
                    yield frame({}, "stop")
                    yield "data: [DONE]\n\n"
                    return
                if mode == "noindex":
                    # 复现供应商只在首帧给出 index 的行为：缺 index 的参数分片曾被整帧丢弃，
                    # 聚合后得到空参数，最终执行 write_file()。
                    yield frame({"role": "assistant", "content": "", "tool_calls": [{
                        "index": 0, "id": "noindex-a", "type": "function",
                        "function": {"name": "write_file", "arguments": ""},
                    }]})
                    yield frame({"tool_calls": [{"function": {
                        "arguments": '{"file_path":' + json.dumps(str(state.target)),
                    }}]})
                    yield frame({"tool_calls": [{"function": {
                        "arguments": ',"content":"完整正文"}',
                    }}]})
                    yield frame({}, "tool_calls")
                    yield "data: [DONE]\n\n"
                    return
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
        settings.agent.llm, api_key="test-only", base_url=server.url, model=mode,
        timeout=timeout, max_output_tokens=2048,
    )
    return replace(settings, agent=replace(settings.agent, llm=llm,
        execution=replace(settings.agent.execution, model_retries=1),
        context=replace(settings.agent.context, context_window=32768)))


@pytest.mark.parametrize("thinking", [False, True])
@pytest.mark.parametrize("provider", ["deepseek", "spark"])
async def test_model_wire_parameters(
    model_server: SimpleNamespace, thinking: bool, provider: str,
) -> None:
    """从实际 HTTP 请求核对思考参数的顶层覆盖和子任务输出上限。"""
    cfg = local_config(model_server, "complete", timeout=5)
    cfg = replace(cfg, agent=replace(cfg.agent, llm=replace(cfg.agent.llm, provider=provider)))
    base = build_chat_model(cfg)
    assert base is not None
    assert build_chat_model(replace(cfg)) is base
    assert build_chat_model(replace(
        cfg, agent=replace(cfg.agent, llm=replace(cfg.agent.llm, temperature=0.61)),
    )) is not base
    client = configure_model_thinking(base, cfg, enable_thinking=thinking)
    assert client is not base
    assert client.client is base.client and client.async_client is base.async_client
    assert base.extra_body == {"thinking": {"type": "disabled"}}
    await client.bind(max_tokens=137).ainvoke("测试")
    payload = model_server.requests[-1]
    assert payload["thinking"] == ({"type": "enabled"} if thinking else {"type": "disabled"})
    assert {key: payload[key] for key in ("max_tokens", "max_completion_tokens") if key in payload} == {"max_tokens": 137}


@pytest.mark.parametrize("thinking", [False, True])
async def test_planner_wire_parameters_follow_config(
    model_server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, thinking: bool,
) -> None:
    """规划模型内部加载并按配置发送温度、输出上限与思考强度。"""
    cfg = local_config(model_server, "planner", timeout=5)
    cfg = replace(cfg, agent=replace(cfg.agent, llm=replace(
        cfg.agent.llm, provider="llamacpp", planner_enable_thinking=thinking,
        reasoning_effort="low", temperature=0.63, max_output_tokens=137,
    )))
    monkeypatch.setattr(pipeline, "build_chat_model", build_chat_model)
    base = build_chat_model(cfg)
    plan = await pipeline.plan_document_search(
        cfg, filename="并发.md", question="并发", doc_map="[C1] 并发", chunk_count=1,
    )
    assert plan.keywords == ("并发",) and plan.chunk_ids == (1,)
    payload = model_server.requests[-1]
    assert payload["temperature"] == 0.63 and payload["max_tokens"] == 137
    assert payload["reasoning_effort"] == ("low" if thinking else "none")
    assert build_chat_model(cfg) is base
    assert base.extra_body == {"reasoning_effort": "none"}


@pytest.mark.parametrize("thinking", [False, True])
async def test_summary_wire_parameters_follow_config(
    model_server: SimpleNamespace, tmp_path: Path, thinking: bool,
) -> None:
    """真实摘要请求按配置独立切换思考，普通请求与基础客户端不被修改。"""
    cfg = local_config(model_server, "complete", timeout=5)
    skills = tmp_path / "skills"
    skills.mkdir()
    cfg = replace(cfg, skills_dir=skills, agent=replace(cfg.agent, llm=replace(
        cfg.agent.llm, provider="deepseek", summary_enable_thinking=thinking,
        temperature=0.71, max_output_tokens=257,
    )))
    base = build_chat_model(cfg)
    model = configure_model_thinking(base, cfg, enable_thinking=not thinking)
    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2)
    result = RunResult()
    graph = build_tutor_agent(model, AgentRunContext(principal, backend, result, cfg))
    history = [HumanMessage(content="历史约束" * 10000), AIMessage(content="已确认"),
               HumanMessage(content="继续")]
    try:
        async for _ in stream_graph(graph, history, result, principal=principal, cfg=cfg):
            pass
    finally:
        await backend.close()
    assert result.final_message.content == "完成"
    assert result.context_messages[0].additional_kwargs["lc_source"] == "summarization"
    summary_request, main_request = model_server.requests
    assert summary_request["thinking"]["type"] == ("enabled" if thinking else "disabled")
    assert main_request["thinking"]["type"] == ("disabled" if thinking else "enabled")
    for payload in model_server.requests:
        assert payload["temperature"] == 0.71 and payload["max_tokens"] == 257
    assert base.extra_body == {"thinking": {"type": "disabled"}}


async def test_vision_wire_parameters_follow_config(
    model_server: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """图片分析和审核共享客户端，真实请求使用配置中的视觉生成参数。"""
    vision_cfg = replace(
        settings.agent.vision, base_url=model_server.url, api_key="test-only", model="complete",
        temperature=0.57, max_tokens=79, timeout=0.5, max_retries=0,
    )
    cfg = replace(settings, agent=replace(settings.agent, vision=vision_cfg))
    monkeypatch.setattr(vision_tools, "settings", cfg)
    assert get_vision_client.cache_info().currsize == 0
    client = get_vision_client(vision_cfg)
    assert get_vision_client(replace(vision_cfg)) is client
    assert get_vision_client(replace(vision_cfg, temperature=0.59)) is not client
    assert await client.review_image("data:image/png;base64,aW1hZ2U=", "分析图片") == "完成"
    assert await review.ainvoke({"image_url": "data:image/png;base64,aW1hZ2U=", "prompt": "审核"}) == "完成"
    assert len(model_server.requests) == 2
    for payload in model_server.requests:
        assert payload["temperature"] == 0.57
        assert payload.get("max_tokens", payload.get("max_completion_tokens")) == 79


@pytest.mark.parametrize("mode", ["native", "text", "unsupported-image"])
async def test_image_request_and_history_use_one_message_path(
    model_server: SimpleNamespace, tmp_path: Path, mode: str,
) -> None:
    """真实请求按能力携图，历史保持引用，部署拒图时只请求一次并明确报错。"""
    cfg = local_config(model_server, "unsupported-image" if mode == "unsupported-image" else "complete",
                       timeout=5)
    skills = tmp_path / "skills"
    skills.mkdir()
    cfg = replace(cfg, skills_dir=skills, agent=replace(cfg.agent, llm=replace(
        cfg.agent.llm, input_modalities=("text",) if mode == "text" else ("text", "image"),
    )))
    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    principal.workspace_dir.mkdir()
    image = b"test-image"
    (principal.workspace_dir / "image.png").write_bytes(image)
    message = HumanMessage(content="分析图片", additional_kwargs={"attachment_refs": [{
        "stored": "image.png", "mime": "image/png", "sha256": hashlib.sha256(image).hexdigest(),
    }]})
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2)
    result = RunResult()
    graph = build_tutor_agent(build_chat_model(cfg), AgentRunContext(principal, backend, result, cfg))

    async def consume() -> None:
        """执行实际生产图并消费事件。"""
        async for _ in stream_graph(graph, [message], result, principal=principal, cfg=cfg):
            pass

    try:
        if mode == "unsupported-image":
            with pytest.raises(ModelCapabilityError) as raised:
                await consume()
            error, retryable = format_run_error(raised.value)
            assert "mmproj" in error and not retryable
        else:
            await consume()
            assert result.final_message.content == "完成"
            saved = result.context_messages[0]
            assert saved.content == message.content and saved.additional_kwargs["attachment_refs"]
    finally:
        await backend.close()
    assert len(model_server.requests) == 1
    content = model_server.requests[0]["messages"][-1]["content"]
    image_blocks = [block for block in content if block["type"] == "image_url"]
    assert bool(image_blocks) is (mode != "text")
    if image_blocks:
        assert image_blocks[0]["image_url"]["url"].startswith("data:image/png;base64,")
    else:
        assert "review" in json.dumps(content, ensure_ascii=False)
    assert message.content == "分析图片" and message.additional_kwargs["attachment_refs"]


async def test_vision_wire_timeout_uses_config(model_server: SimpleNamespace) -> None:
    """视觉请求使用配置中的短超时且关闭额外重试，不等待服务端延迟结束。"""
    client = get_vision_client(replace(
        settings.agent.vision, base_url=model_server.url, api_key="test-only", model="headers",
        timeout=0.05, max_retries=0,
    ))
    with pytest.raises(ModelTimeoutError):
        await client.review_image("data:image/png;base64,aW1hZ2U=", "分析图片")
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
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2)
    model = build_chat_model(cfg)
    assert model is not None
    result = RunResult()
    run_ctx = AgentRunContext(principal=principal, backend=backend, result=result, cfg=cfg)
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
        await backend.close()
        await model.root_async_client.close()
        model.root_client.close()


def test_model_timeout_error_message() -> None:
    """模型超时提示明确可重试且不误报为整轮超时。"""
    msg, retryable = format_run_error(ModelTimeoutError("请求超时"))
    assert "模型请求超时" in msg and retryable and "本轮" not in msg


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
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2)
    model = build_chat_model(cfg)
    result = RunResult()
    run_ctx = AgentRunContext(principal=principal, backend=backend, result=result, cfg=cfg)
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
        await backend.close()
        await model.root_async_client.close()
        model.root_client.close()


async def test_missing_tool_call_index_never_produces_empty_arguments(
    model_server: SimpleNamespace, tmp_path: Path,
) -> None:
    """供应商省略 index 时参数仍完整聚合，不会退化成空参数工具调用。"""
    from app.chat.model import ModelProtocolError

    skills = tmp_path / "skills"
    skills.mkdir()
    cfg = replace(local_config(model_server, "noindex", timeout=5), skills_dir=skills)
    principal = ChatPrincipal("u", "c", tmp_path, tmp_path / "memory")
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2)
    model = build_chat_model(cfg)
    assert model is not None
    result = RunResult()
    run_ctx = AgentRunContext(principal=principal, backend=backend, result=result, cfg=cfg)
    graph = build_tutor_agent(model, run_ctx)
    try:
        async for _ in stream_graph(graph, [HumanMessage(content="写文件")], result,
                                    principal=principal, cfg=cfg):
            pass
        assert result.final_message is not None
        assert model_server.target.read_text() == "完整正文"
        assert "write_file" in result.tool_calls
        # 聚合后的参数必须完整，而不是空字典。
        assert not any(
            isinstance(message, ToolMessage) and message.name == "write_file"
            and message.status == "error" and "Field required" in str(message.content)
            for message in result.context_messages
        )
    except ModelProtocolError as exc:
        pytest.fail(f"缺少 index 的分片被错误丢弃：{exc}")
    finally:
        await backend.close()
        await model.root_async_client.close()
        model.root_client.close()
