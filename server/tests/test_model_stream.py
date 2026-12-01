"""真实本地 HTTP 流的总时限、停流、取消与工具调用原子性回归。"""

from __future__ import annotations

import asyncio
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
from langchain_core.messages import HumanMessage, ToolMessage
from langchain_openai import StreamChunkTimeoutError

from app.chat.agent.tutor import build_tutor_agent
from app.chat.model import build_chat_model
from app.chat.schemas import RunResult
from app.chat.stream import format_run_error, stream_graph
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


def local_config(server: SimpleNamespace, mode: str, *, total: float, idle: float) -> AppSettings:
    """用独立时限和无效测试密钥构造本地模型配置。"""
    llm = replace(
        settings.agent.llm, api_key="test-only", base_url=server.url, model=mode,
        timeout=total, stream_chunk_timeout=idle, max_retries=1, context_window=32768,
        max_tokens=2048, max_completion_tokens=None, extra_body={}, thinking_extra_body={},
    )
    return replace(settings, agent=replace(settings.agent, llm=llm))


@pytest.mark.parametrize("thinking", [False, True])
@pytest.mark.parametrize("budget_key", ["max_tokens", "max_completion_tokens"])
async def test_model_wire_parameters(
    model_server: SimpleNamespace, thinking: bool, budget_key: str,
) -> None:
    """从实际 HTTP 请求核对思考参数的顶层覆盖和子任务输出上限。"""
    cfg = local_config(model_server, "complete", total=5, idle=5)
    llm = replace(
        cfg.agent.llm, max_tokens=2048 if budget_key == "max_tokens" else None,
        max_completion_tokens=2048 if budget_key == "max_completion_tokens" else None,
        extra_body={"thinking": {"type": "disabled", "off_only": True}, "shared_option": 42},
        thinking_extra_body={"thinking": {"type": "enabled"}},
    )
    client = build_chat_model(replace(cfg, agent=replace(cfg.agent, llm=llm)), enable_thinking=thinking)
    assert client is not None
    await client.bind(max_tokens=137).ainvoke("测试")
    payload = model_server.requests[-1]
    assert payload["thinking"] == ({"type": "enabled"} if thinking else {"type": "disabled", "off_only": True})
    assert payload["shared_option"] == 42
    assert {key: payload[key] for key in ("max_tokens", "max_completion_tokens") if key in payload} == {budget_key: 137}


@pytest.mark.parametrize("stream,field,other_field", [
    (True, "reasoning", "reasoning_content"), (False, "reasoning_content", "reasoning"),
])
async def test_tool_reasoning_wire_scope(
    model_server: SimpleNamespace, stream: bool, field: str, other_field: str,
) -> None:
    """同一轮工具续写按原字段发送思考，换模型或开始新一轮后不再发送。"""
    cfg = local_config(model_server, "reasoning-tool", total=5, idle=5)
    client = build_chat_model(cfg, enable_thinking=True)
    assert client is not None
    client.streaming = stream
    question = HumanMessage(content="查资料")
    reply = await client.ainvoke([question])
    history = [question, reply, ToolMessage(content="资料", tool_call_id="t1")]
    await client.ainvoke(history)
    payload = model_server.requests[-1]
    assert "thinking" not in payload and "reasoning_effort" not in payload
    assistant = payload["messages"][1]
    assert assistant[field] == "选择工具" and other_field not in assistant
    await client.ainvoke([*history, HumanMessage(content="新问题")])
    assert not {field, other_field}.intersection(model_server.requests[-1]["messages"][1])
    other = build_chat_model(local_config(model_server, "complete", total=5, idle=5))
    assert other is not None
    await other.ainvoke(history)
    assert not {field, other_field}.intersection(model_server.requests[-1]["messages"][1])


@pytest.mark.parametrize("mode", ["continuous", "headers"])
async def test_total_deadline_covers_headers_and_continuous_stream(
    model_server: SimpleNamespace, mode: str,
) -> None:
    """持续出包和建连后迟迟不返回响应头都不能越过整次请求时限。"""
    model = build_chat_model(local_config(model_server, mode, total=0.3, idle=1))
    assert model is not None
    start = asyncio.get_running_loop().time()
    try:
        with pytest.raises(ModelTimeoutError, match="总时限"):
            await model.ainvoke("测试")
        assert asyncio.get_running_loop().time() - start < 1.5
        assert model_server.attempts[mode] == 1
        if mode == "continuous":
            async with asyncio.timeout(1):
                while not model_server.closed.get(mode):
                    await asyncio.sleep(0.005)
    finally:
        await model.root_async_client.close()
        model.root_client.close()


async def test_idle_deadline_is_independent_and_closes_response(model_server: SimpleNamespace) -> None:
    """停流触发独立分片时限，保留异常分片数并关闭底层 HTTP 响应。"""
    model = build_chat_model(local_config(model_server, "idle", total=2, idle=0.1))
    assert model is not None
    try:
        with pytest.raises(StreamChunkTimeoutError) as caught:
            await model.ainvoke("测试")
        assert caught.value.chunks_received == 1
        async with asyncio.timeout(1):
            while not model_server.closed.get("idle"):
                await asyncio.sleep(0.005)
        assert model_server.attempts["idle"] == 1
    finally:
        await model.root_async_client.close()
        model.root_client.close()


async def test_cancellation_propagates_and_closes_response(model_server: SimpleNamespace) -> None:
    """用户取消原样传播，不被改成可重试的模型超时。"""
    model = build_chat_model(local_config(model_server, "idle", total=2, idle=1))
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

    def capture(action: str, detail: str = "", **kwargs: Any) -> None:
        """收集尝试编号，不记录请求正文。"""
        logs.append(action + " " + detail)

    monkeypatch.setattr(trace, "log", capture)
    skills = tmp_path / "skills"
    skills.mkdir()
    cfg = replace(local_config(model_server, mode, total=0.3, idle=0.1), skills_dir=skills)
    principal = ChatPrincipal("u", "c", tmp_path, tmp_path / "memory")
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2)
    model = build_chat_model(cfg)
    assert model is not None
    result = RunResult()
    graph = build_tutor_agent(model, model, backend=backend, principal=principal, result=result, cfg=cfg)
    events = []
    try:
        try:
            async for event in stream_graph(
                graph, [HumanMessage(content="测试")], result, max_steps=5,
                context_window=cfg.agent.llm.context_window, principal=principal,
            ):
                events.append(event)
        except StreamChunkTimeoutError:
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


def test_model_and_stream_timeouts_have_distinct_user_errors() -> None:
    """模型整次超时和分片停流分别提示，不误报成整轮超时。"""
    total, _ = format_run_error(ModelTimeoutError("总时限"))
    idle, _ = format_run_error(StreamChunkTimeoutError(120, chunks_received=1))
    assert "模型请求超时" in total and "分片" in idle
    assert "本轮" not in total + idle


@pytest.mark.parametrize("field", ["timeout", "stream_chunk_timeout"])
@pytest.mark.parametrize("value", [0, -1, float("inf"), float("nan")])
def test_model_deadlines_reject_invalid_config(
    monkeypatch: pytest.MonkeyPatch, field: str, value: float,
) -> None:
    """非法时限在配置边界明确拒绝，避免底层静默关闭或替换超时保护。"""
    from app import config

    raw = {**config._RAW, "agent": {
        **config._RAW["agent"], "llm": {**config._RAW["agent"]["llm"], field: value},
    }}
    monkeypatch.setattr(config, "_RAW", raw)
    with pytest.raises(ValueError, match=field):
        config.load_settings()


def test_model_deadlines_have_independent_config_and_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """请求总时限不限制分片配置，省略分片配置时固定使用 120 秒默认值。"""
    from app import config

    text = {**config._RAW["agent"]["llm"], "timeout": 30}
    text.pop("stream_chunk_timeout", None)
    monkeypatch.setattr(config, "_RAW", {**config._RAW, "agent": {"llm": text}})
    cfg = config.load_settings()
    assert cfg.agent.llm.timeout == 30
    assert cfg.agent.llm.stream_chunk_timeout == 120


@pytest.mark.parametrize("mode", ["eof", "invalidjson"])
async def test_truncated_protocol_never_commits_or_executes_tools(
    model_server: SimpleNamespace, tmp_path: Path, mode: str,
) -> None:
    """HTTP 200 后缺少完成标记可有限重试，完整结束但 JSON 非法则直接失败。"""
    from langchain_core.exceptions import ModelConnectionError

    from app.chat.model import ModelProtocolError

    skills = tmp_path / "skills"
    skills.mkdir()
    cfg = replace(local_config(model_server, mode, total=2, idle=1), skills_dir=skills)
    principal = ChatPrincipal("u", "c", tmp_path, tmp_path / "memory")
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2)
    model = build_chat_model(cfg)
    result = RunResult()
    graph = build_tutor_agent(model, model, backend=backend, principal=principal,
                              result=result, cfg=cfg)
    try:
        with pytest.raises(ModelConnectionError if mode == "eof" else ModelProtocolError):
            async for _ in stream_graph(graph, [HumanMessage(content="测试协议")], result,
                                        max_steps=5, context_window=cfg.agent.llm.context_window,
                                        principal=principal):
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
    cfg = replace(local_config(model_server, "noindex", total=5, idle=2), skills_dir=skills)
    principal = ChatPrincipal("u", "c", tmp_path, tmp_path / "memory")
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2)
    model = build_chat_model(cfg)
    assert model is not None
    result = RunResult()
    graph = build_tutor_agent(model, model, backend=backend, principal=principal,
                              result=result, cfg=cfg)
    try:
        async for _ in stream_graph(graph, [HumanMessage(content="写文件")], result,
                                    max_steps=5, context_window=cfg.agent.llm.context_window,
                                    principal=principal):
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
