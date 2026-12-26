"""MCP 运行时：配置校验、按需加载执行、真实 stdio 错误边界、排水生命周期与取消语义。"""

from __future__ import annotations

import asyncio
import json
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from fastmcp import Client, FastMCP
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.tools import ToolException
from langgraph.prebuilt.tool_node import ToolCallRequest
from loguru import logger
from mcp import MCPError

from tests.token_support import stream_tutor, get_default_model_runtime
from app.agent.mcp.middleware import MCPToolsMiddleware
from app.agent.mcp.runtime import (
    MCPConfigError,
    MCPPolicy,
    MCPServerClosed,
    MCPRuntime,
    MCPServerSpec,
    _ToolNames,
    _handle_tool_error,
)
from app.agent.mcp.tools import build_mcp_tools

FIXTURE_SERVER = Path(__file__).with_name("mcp_fixture_server.py")


def _policy(allow: frozenset[str]) -> MCPPolicy:
    """构造测试用角色策略，统一授权与 Schema 预算上限。"""
    return MCPPolicy(allow=allow, max_loaded=6, max_schema_bytes=32768)


class BoundModel(GenericFakeChatModel):
    """允许 Agent 绑定工具而不访问外部模型的脚本响应。"""

    disable_streaming: bool = True

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        return self


def _runtime(monkeypatch: pytest.MonkeyPatch, servers: dict[str, FastMCP], *, scope: str = "run") -> MCPRuntime:
    """把配置中的每个 Server 的 Client 替换为进程内 FastMCP，返回真实 Runtime。"""
    def build_client(self: MCPServerSpec, workspace: Path | None) -> Client[Any]:
        return Client(servers[self.name], timeout=self.timeout)

    monkeypatch.setattr(MCPServerSpec, "build_client", build_client)
    specs = [
        MCPServerSpec(name=name, scope=scope, server=object(), timeout=None)  # type: ignore[arg-type]
        for name in servers
    ]
    return MCPRuntime(specs)


def _stdio_runtime(tmp_path: Path, *, timeout_ms: int = 800) -> MCPRuntime:
    """用真实 stdio 子进程 Server 构造 Runtime，走 MCPRuntime.load 的完整配置校验路径。"""
    config = tmp_path / "mcp.json"
    config.write_text(json.dumps({"mcpServers": {"local": {
        "command": sys.executable,
        "args": [str(FIXTURE_SERVER)],
        "scope": "run",
        "timeout": timeout_ms,
    }}}), encoding="utf-8")
    runtime = MCPRuntime.load(config)
    assert runtime is not None
    return runtime


def _request(session: Any, key: str, args: dict[str, Any]) -> ToolCallRequest:
    """构造一条已加载该工具的模型工具调用请求。"""
    ref = session.ref_for_key(key)
    assert ref is not None
    return ToolCallRequest(
        tool_call={"name": ref.call_name, "args": args, "id": "call-1", "type": "tool_call"},
        tool=None,
        state={"mcp_loaded": [key]},
        runtime=None,  # type: ignore[arg-type]
    )


async def _call_through_middleware(
    middleware: MCPToolsMiddleware,
    session: Any,
    key: str,
    args: dict[str, Any],
) -> ToolMessage:
    """用真实请求走一遍中间件分发，handler 直接调用被解析出的工具。"""
    async def handler(request: ToolCallRequest) -> Any:
        assert request.tool is not None
        return await request.tool.ainvoke({
            "name": request.tool.name, "args": args, "id": "call-1", "type": "tool_call",
        })

    result = await middleware.awrap_tool_call(_request(session, key, args), handler)
    assert isinstance(result, ToolMessage)
    return result


def test_config_loading_expands_env_and_isolates_servers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """文件级错误抛错；单 Server 缺变量/非法 scope/不支持的 WORKSPACE 字段仅跳过自己；run 建连时才替换工作区。"""
    monkeypatch.setenv("MCP_TEST_TOKEN", "secret-value")
    config = tmp_path / "mcp.json"
    config.write_text(json.dumps({"mcpServers": {
        "good": {"command": "echo", "args": ["${WORKSPACE}"], "env": {"TOKEN": "${MCP_TEST_TOKEN}"}},
        "remote": {
            "url": "https://example.com/mcp?workspace=${WORKSPACE}",
            "headers": {"X-Workspace": "${WORKSPACE}"},
        },
        "bad_scope": {"command": "echo", "scope": "session"},
        "missing": {"command": "echo", "env": {"TOKEN": "${MCP_ABSENT_TEST_TOKEN}"}},
        "process_ws": {"command": "echo", "scope": "process", "args": ["${WORKSPACE}"]},
        "oauth": {"url": "https://example.com/mcp", "auth": "oauth"},
        "remote_bad_field": {"url": "https://example.com/mcp", "description": "${WORKSPACE}"},
        "stdio_bad_field": {"command": "${WORKSPACE}/bin/server"},
    }}), encoding="utf-8")
    runtime = MCPRuntime.load(config)
    assert runtime is not None
    assert [spec.name for spec in runtime.specs] == ["good", "remote"]
    workspace = tmp_path / "work"
    workspace.mkdir()
    transport = runtime.specs[0].build_client(workspace).transport
    assert transport.cwd == str(workspace)
    assert transport.args == [str(workspace)]
    assert transport.env["TOKEN"] == "secret-value"
    assert "MCP_TEST_TOKEN" not in {key for key in transport.env}

    remote_transport = runtime.specs[1].build_client(workspace).transport
    assert str(remote_transport.url) == f"https://example.com/mcp?workspace={workspace}"
    assert remote_transport.headers == {"X-Workspace": str(workspace)}

    for bad in ("{", "{}", "[]"):
        config.write_text(bad, encoding="utf-8")
        with pytest.raises(MCPConfigError):
            MCPRuntime.load(config)
    with pytest.raises(MCPConfigError):
        MCPRuntime.load(tmp_path / "absent.json")
    monkeypatch.setattr("app.agent.mcp.runtime.DEFAULT_MCP_CONFIG", tmp_path / "disabled.json")
    assert MCPRuntime.load() is None


def test_tool_names_are_idempotent_unique_and_bounded() -> None:
    """重复注册返回同一身份与同名；清洗后同名/超长/冲突按线性探测消歧，名字 ≤64 且以 mcp__ 开头。"""
    names = _ToolNames()
    first_ref = names.register("filesystem", "read_file")
    assert first_ref is names.register("filesystem", "read_file")
    first = first_ref.call_name
    assert first.startswith("mcp__") and len(first) <= 64
    long_a = names.register("server", "x" * 200).call_name
    long_b = names.register("server", "x" * 199 + "y").call_name
    assert long_a != long_b and len(long_a) <= 64 and len(long_b) <= 64
    dotted = names.register("a.b", "c.d").call_name
    underscored = names.register("a_b", "c_d").call_name
    assert dotted != underscored
    assert names.ref_for_call(first).key == "filesystem/read_file"
    assert names.ref_for_key("filesystem/read_file") is first_ref


def test_handle_tool_error_only_converts_server_reported_errors() -> None:
    """只有带 tool_content 的服务端 isError 结果转内容块；其它 ToolException 原样上抛。"""
    local = ToolException("local failure")
    with pytest.raises(ToolException) as caught:
        _handle_tool_error(local)
    assert caught.value is local

    class ServerReported(ToolException):
        """模拟 Adapter 的 isError 结果异常，携带原始内容块。"""

        def __init__(self) -> None:
            super().__init__("server failure")
            self.tool_content = [{"type": "text", "text": "业务失败详情"}]

    assert _handle_tool_error(ServerReported()) == [{"type": "text", "text": "业务失败详情"}]


async def test_real_stdio_adapter_boundaries_and_connection_recovery(
    tmp_path: Path,
) -> None:
    """真实子进程 Server：isError 保留内容；超时/转换失败保持未知且不退役；进程死亡才排水并重建。"""
    runtime = _stdio_runtime(tmp_path)
    session = runtime.open_session(tmp_path)
    allow = frozenset({"local/*"})
    catalog = await session.catalog(allow)
    assert {"local/echo", "local/fail", "local/slow", "local/crash", "local/audio"} <= {
        info.ref.key for info in catalog
    }
    middleware = MCPToolsMiddleware(session, _policy(allow))
    connection = session.connection_for("local")
    assert connection is not None
    generation = connection._current
    assert generation is not None and generation.number == 1

    ok = await _call_through_middleware(middleware, session, "local/echo", {"value": 5})
    assert ok.status == "success" and "5" in str(ok.content)

    # 成功结果中的图片内容块仍由 Adapter 转成 LangChain image block，不被错误处理改动。
    image = await _call_through_middleware(middleware, session, "local/image", {})
    assert image.status == "success" and isinstance(image.content, list)
    assert any(isinstance(block, dict) and block.get("type") == "image" for block in image.content)

    # 服务端 isError=True：保留原始错误内容为错误 ToolMessage，不退役连接。
    failed = await _call_through_middleware(middleware, session, "local/fail", {})
    assert failed.status == "error" and "业务失败详情：参数不合法" in str(failed.content)
    assert "结果未知" not in str(failed.content)
    assert connection._current is generation

    # 真实超时：Adapter 上抛 MCPError(-32001)，Middleware 判未知；连接仍健康，不退役。
    slow = await _call_through_middleware(middleware, session, "local/slow", {"seconds": 2})
    assert slow.status == "error" and "结果未知" in str(slow.content)
    assert connection._current is generation and connection._draining is None
    after_timeout = await _call_through_middleware(middleware, session, "local/echo", {"value": 6})
    assert after_timeout.status == "success" and "6" in str(after_timeout.content)

    # 真实内容转换失败（音频块不被 Adapter 支持）：结果未知，但连接健康，不退役、不重启 Server。
    audio = await _call_through_middleware(middleware, session, "local/audio", {})
    assert audio.status == "error" and "结果未知" in str(audio.content)
    assert connection._current is generation and connection._draining is None
    after_audio = await _call_through_middleware(middleware, session, "local/echo", {"value": 7})
    assert after_audio.status == "success" and "7" in str(after_audio.content)

    # 服务端进程死亡：结果未知 + 探测失败 → 退役旧代；下一次调用等待旧代关闭后新建第 2 代。
    crashed = await _call_through_middleware(middleware, session, "local/crash", {})
    assert crashed.status == "error" and "结果未知" in str(crashed.content)
    assert connection._current is None and connection._draining is generation
    recovered = await _call_through_middleware(middleware, session, "local/echo", {"value": 8})
    assert recovered.status == "success" and "8" in str(recovered.content)
    assert generation.closed_event.is_set() and generation.retired
    assert connection._current is not None and connection._current.number == 2
    assert connection._draining is None

    await session.aclose()
    await runtime.aclose()
    assert connection.closed


async def test_drain_blocks_new_generation_until_old_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """退役后禁止新调用进入旧代；在途调用结束并关闭旧代后才建立新代。"""
    server = FastMCP("local")

    @server.tool
    async def echo(value: int) -> int:
        """原样返回整数。"""
        return value

    runtime = _runtime(monkeypatch, {"local": server})
    session = runtime.open_session(tmp_path)
    allow = frozenset({"local/*"})
    await session.catalog(allow)
    connection = session.connection_for("local")
    assert connection is not None
    old = connection._current
    assert old is not None and old.number == 1

    lease_cm = connection.lease()
    held = await lease_cm.__aenter__()
    assert held is old and old.inflight == 1

    refresh_task = asyncio.create_task(connection.refresh())
    ensure_task = asyncio.create_task(connection.ensure())
    await asyncio.sleep(0.02)
    assert not refresh_task.done() and not ensure_task.done()
    assert old.retired and connection._current is None and connection._draining is old
    assert connection._number == 1

    await lease_cm.__aexit__(None, None, None)
    refreshed = await asyncio.wait_for(refresh_task, timeout=2)
    ensured = await asyncio.wait_for(ensure_task, timeout=2)
    assert refreshed is ensured and refreshed is not old
    assert refreshed.number == 2 and old.closed_event.is_set()
    assert connection._draining is None and connection._current is refreshed

    await session.aclose()


async def test_cancellation_keeps_connection_alive(tmp_path: Path) -> None:
    """取消工具调用只归还租约，不探测、不退役共享连接，后续调用仍可用。"""
    runtime = _stdio_runtime(tmp_path)
    session = runtime.open_session(tmp_path)
    allow = frozenset({"local/*"})
    await session.catalog(allow)
    middleware = MCPToolsMiddleware(session, _policy(allow))
    connection = session.connection_for("local")
    assert connection is not None
    generation = connection._current
    assert generation is not None

    async def handler(request: ToolCallRequest) -> Any:
        assert request.tool is not None
        return await request.tool.ainvoke({
            "name": request.tool.name, "args": {"seconds": 5}, "id": "call-1", "type": "tool_call",
        })

    task = asyncio.create_task(
        middleware.awrap_tool_call(_request(session, "local/slow", {"seconds": 5}), handler)
    )
    await asyncio.sleep(0.2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.05)
    assert connection._current is generation and not generation.retired
    assert connection._draining is None and generation.inflight == 0

    ok = await _call_through_middleware(middleware, session, "local/echo", {"value": 11})
    assert ok.status == "success" and "11" in str(ok.content)
    assert connection._current is generation

    await session.aclose()
    await runtime.aclose()


async def test_local_errors_and_server_answered_errors_do_not_retire_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """本地执行异常判未知但探测健康即不退役；服务端明确应答错误判失败且不退役。"""
    server = FastMCP("local")

    @server.tool
    async def echo(value: int) -> int:
        """原样返回整数。"""
        return value

    runtime = _runtime(monkeypatch, {"local": server})
    session = runtime.open_session(tmp_path)
    allow = frozenset({"local/*"})
    await session.catalog(allow)
    middleware = MCPToolsMiddleware(session, _policy(allow))
    connection = session.connection_for("local")
    assert connection is not None
    generation = connection._current
    assert generation is not None

    async def local_error(request: ToolCallRequest) -> Any:
        raise RuntimeError("本地内容转换失败：secret-detail")

    unknown = await middleware.awrap_tool_call(_request(session, "local/echo", {"value": 1}), local_error)
    assert isinstance(unknown, ToolMessage) and unknown.status == "error"
    assert "结果未知" in str(unknown.content)
    assert "secret-detail" not in str(unknown.content)
    assert connection._current is generation and connection._draining is None

    async def server_error(request: ToolCallRequest) -> Any:
        raise MCPError(-32602, "Invalid params", None)

    answered = await middleware.awrap_tool_call(_request(session, "local/echo", {"value": 1}), server_error)
    assert isinstance(answered, ToolMessage) and answered.status == "error"
    assert "执行失败" in str(answered.content) and "结果未知" not in str(answered.content)
    assert "Invalid params" not in str(answered.content)
    assert connection._current is generation and connection._draining is None

    ok = await _call_through_middleware(middleware, session, "local/echo", {"value": 2})
    assert ok.status == "success"
    await session.aclose()


async def test_connection_failure_message_and_log_are_redacted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """建连失败回执只含异常类型，不含 URL/凭据；日志保留脱敏后的详情。"""
    secret_url = "https://user:pass@example.com/mcp?token=secret-value"
    runtime = MCPRuntime([MCPServerSpec(name="local", scope="run", server=object(), timeout=None)])  # type: ignore[arg-type]
    call_name = runtime.names.register("local", "echo").call_name
    session = runtime.open_session(tmp_path)
    middleware = MCPToolsMiddleware(
        session=session, policy=_policy(frozenset({"local/*"})),
    )

    def fail_build(self: MCPServerSpec, workspace: Path | None) -> Client[Any]:
        raise RuntimeError(f"cannot connect {secret_url}")

    monkeypatch.setattr(MCPServerSpec, "build_client", fail_build)
    request = ToolCallRequest(
        tool_call={"name": call_name, "args": {}, "id": "call-1", "type": "tool_call"},
        tool=None,
        state={"mcp_loaded": ["local/echo"]},
        runtime=None,  # type: ignore[arg-type]
    )

    async def handler(request: ToolCallRequest) -> Any:
        raise AssertionError("建连失败时不得进入执行")

    records: list[str] = []
    sink = logger.add(lambda message: records.append(str(message)), level="WARNING")
    try:
        message = await middleware.awrap_tool_call(request, handler)
    finally:
        logger.remove(sink)

    assert isinstance(message, ToolMessage) and message.status == "error"
    assert "未执行" in str(message.content) and "RuntimeError" in str(message.content)
    for secret in ("secret-value", "user:pass", "example.com"):
        assert secret not in str(message.content)
    joined = "".join(records)
    assert "[redacted]" in joined and "secret-value" not in joined and "user:pass" not in joined
    await session.aclose()


async def test_explorer_mounts_mcp_tools_when_role_is_authorized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explorer 与 Tutor/Worker 一样按角色配置挂载动态 MCP 中间件。"""
    from app.agent.roles.explorer import build_explorer_agent
    from app.agent.execution.contracts import AgentRunContext, ChatPrincipal
    from app.core.config import settings

    async def ping() -> str:
        """返回固定值。"""
        return "pong"

    server = FastMCP("local")
    server.add_tool(ping)
    runtime = _runtime(monkeypatch, {"local": server})
    session = runtime.open_session(tmp_path)
    cfg = replace(settings, agent=replace(
        settings.agent,
        mcp=replace(settings.agent.mcp, allow={"explorer": ("local/*",)}),
    ))
    run_ctx = AgentRunContext(
        principal=ChatPrincipal("u", "c", tmp_path, tmp_path / "memory"),
        cfg=cfg,
        mcp_session=session,
    )
    agent = build_explorer_agent(
        BoundModel(messages=iter([AIMessage(content="完成")])),
        run_ctx,
    )
    mcp = next(item for item in agent["middleware"] if isinstance(item, MCPToolsMiddleware))
    assert mcp.policy.allow == frozenset({"local/*"})
    assert {tool.name for tool in mcp.tools} == {
        "search_mcp_tools", "load_mcp_tool", "unload_mcp_tool",
    }
    await session.aclose()


async def test_load_tool_checks_permission_before_lookup_and_connect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """已登记但未授权的工具直接拒绝，不触发 lookup/建连；未知身份不触网。"""
    server = FastMCP("local")

    @server.tool
    async def echo() -> str:
        """返回固定文本。"""
        return "ok"

    builds: list[str] = []

    def build_client(self: MCPServerSpec, workspace: Path | None) -> Client[Any]:
        builds.append(self.name)
        return Client(server, timeout=self.timeout)

    monkeypatch.setattr(MCPServerSpec, "build_client", build_client)
    runtime = MCPRuntime([MCPServerSpec(name="local", scope="run", server=object(), timeout=None)])  # type: ignore[arg-type]
    owner = runtime.open_session(tmp_path)
    await owner.catalog(frozenset({"local/*"}))
    assert builds == ["local"]
    await owner.aclose()

    worker = runtime.open_session(tmp_path)
    assert worker.ref_for("local/echo") is not None  # 进程级命名表已登记，可被猜测
    _, load_tool, _ = build_mcp_tools(worker, _policy(frozenset({"other/*"})))
    fake = SimpleNamespace(state={}, tool_call_id="call-1")
    denied = await load_tool.coroutine(mcp_tool="local/echo", runtime=fake)  # type: ignore[union-attr]
    assert isinstance(denied, str) and "无权" in denied
    assert builds == ["local"]
    connection = worker.connection_for("local")
    assert connection is not None and connection._current is None

    missing = await load_tool.coroutine(mcp_tool="local/ghost", runtime=fake)  # type: ignore[union-attr]
    assert isinstance(missing, str) and "没有找到" in missing
    assert builds == ["local"]
    await worker.aclose()
    await runtime.aclose()


async def test_run_close_waits_for_inflight_call_and_process_close_is_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Run 关闭等待在途调用结束再关连接；process Runtime 关闭幂等并拒绝新调用。"""
    server = FastMCP("local")
    started = asyncio.Event()
    release = asyncio.Event()

    @server.tool
    async def hold() -> str:
        """等待测试放行后返回。"""
        started.set()
        await release.wait()
        return "held"

    runtime = _runtime(monkeypatch, {"local": server})
    session = runtime.open_session(tmp_path)
    allow = frozenset({"local/*"})
    await session.catalog(allow)
    middleware = MCPToolsMiddleware(session, _policy(allow))
    connection = session.connection_for("local")
    assert connection is not None
    generation = connection._current
    assert generation is not None

    task = asyncio.create_task(_call_through_middleware(middleware, session, "local/hold", {}))
    await asyncio.wait_for(started.wait(), timeout=2)
    closing = asyncio.create_task(session.aclose())
    await asyncio.sleep(0.05)
    assert not closing.done()
    assert connection._current is None and connection._draining is generation
    release.set()
    result = await asyncio.wait_for(task, timeout=2)
    assert result.status == "success" and "held" in str(result.content)
    await asyncio.wait_for(closing, timeout=2)
    assert generation.closed_event.is_set() and connection.closed
    await session.aclose()  # 幂等

    # process 作用域：Runtime 关闭幂等，关闭后拒绝新调用。
    process_runtime = _runtime(monkeypatch, {"local": server}, scope="process")
    process_session = process_runtime.open_session(tmp_path)
    await process_session.catalog(allow)
    process_connection = process_session.connection_for("local")
    assert process_connection is not None
    await process_session.aclose()
    assert not process_connection.closed
    await process_runtime.aclose()
    await process_runtime.aclose()
    assert process_connection.closed
    with pytest.raises(MCPServerClosed):
        await process_connection.ensure()


async def test_process_scope_cancellation_keeps_shared_connection_for_other_session(
    tmp_path: Path,
) -> None:
    """process 作用域：一个 Session 取消调用不退役共享连接，另一个 Session 仍可调用。"""
    config = tmp_path / "mcp.json"
    config.write_text(json.dumps({"mcpServers": {"local": {
        "command": sys.executable,
        "args": [str(FIXTURE_SERVER)],
        "scope": "process",
        "timeout": 2000,
    }}}), encoding="utf-8")
    runtime = MCPRuntime.load(config)
    assert runtime is not None
    allow = frozenset({"local/*"})
    first, second = runtime.open_session(tmp_path / "w1"), runtime.open_session(tmp_path / "w2")
    await first.catalog(allow)
    await second.catalog(allow)
    connection = first.connection_for("local")
    assert connection is not None and connection is second.connection_for("local")
    generation = connection._current
    assert generation is not None

    async def handler(request: ToolCallRequest) -> Any:
        assert request.tool is not None
        return await request.tool.ainvoke({
            "name": request.tool.name, "args": {"seconds": 5}, "id": "call-1", "type": "tool_call",
        })

    task = asyncio.create_task(
        MCPToolsMiddleware(
            session=first, policy=_policy(allow),
        ).awrap_tool_call(_request(first, "local/slow", {"seconds": 5}), handler)
    )
    await asyncio.sleep(0.2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert connection._current is generation and not generation.retired
    assert connection._draining is None

    middleware = MCPToolsMiddleware(session=second, policy=_policy(allow))
    ok = await _call_through_middleware(middleware, second, "local/echo", {"value": 21})
    assert ok.status == "success" and "21" in str(ok.content)
    assert connection._current is generation
    await first.aclose()
    assert not connection.closed and connection._current is generation
    await second.aclose()
    await runtime.aclose()
    assert connection.closed


async def test_close_failure_does_not_block_other_connections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """单个连接关闭失败只记录，不阻止同一 Runtime 的其它连接完成关闭。"""
    def server(name: str) -> FastMCP:
        s = FastMCP(name)

        @s.tool
        async def a() -> str:
            """a。"""
            return "a"

        return s

    runtime = _runtime(monkeypatch, {"one": server("one"), "two": server("two")}, scope="process")
    session = runtime.open_session(tmp_path)
    await session.catalog(frozenset({"one/*", "two/*"}))
    one, two = runtime.connection_for("one"), runtime.connection_for("two")
    assert one is not None and two is not None
    original = one.aclose
    attempts = 0

    async def flaky() -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("close failed")
        await original()

    monkeypatch.setattr(one, "aclose", flaky)
    await runtime.aclose()
    assert two.closed and two._current is None
    assert not one.closed
    await one.aclose()  # 第二次调用走原实现，测试收尾不泄漏连接
    assert one.closed


async def test_permission_prefilter_and_true_refresh_remove_stale_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """空 allow 不建连；未授权 Server 不预连接；refresh 真正重新 list_tools 并使被删工具失效。"""
    def server(name: str) -> FastMCP:
        s = FastMCP(name)

        @s.tool
        async def a() -> str:
            """a。"""
            return "a"

        return s

    servers = {"one": server("one"), "two": server("two")}
    rt = _runtime(monkeypatch, servers)
    session = rt.open_session(tmp_path)
    assert await session.catalog(frozenset()) == []
    assert session.connection_for("one")._current is None
    assert session.connection_for("two")._current is None

    allow = frozenset({"one/*"})
    catalog = await session.catalog(allow)
    assert {info.ref.key for info in catalog} == {"one/a"}
    assert session.connection_for("one")._current is not None
    assert session.connection_for("two")._current is None

    # 服务端新增工具：普通 catalog 不重新发现；refresh=True 才重新 list_tools 并登记新工具。
    one = servers["one"]

    async def b() -> str:
        """b。"""
        return "b"

    one.add_tool(b)
    assert {info.ref.key for info in await session.catalog(allow)} == {"one/a"}
    refreshed = await session.catalog(allow, refresh=True)
    assert {info.ref.key for info in refreshed} == {"one/a", "one/b"}

    # 当前目录是可见集合的必要条件：state 里不存在的旧 key 不进入注入或计数。
    loaded = ["one/a", "one/ghost", "one/b"]
    visible = await session.visible(loaded, allow, 6, 32768)
    assert [info.ref.key for info in visible] == ["one/a", "one/b"]
    await session.aclose()


async def test_middleware_blocks_unloaded_and_unauthorized_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """未加载/未授权调用返回回执且不会进入 handler；空 allow 连目录都需显式授权。"""
    server = FastMCP("local")
    calls: list[str] = []

    @server.tool
    async def echo() -> str:
        """记录一次真实调用。"""
        calls.append("called")
        return "ok"

    runtime = _runtime(monkeypatch, {"local": server})
    session = runtime.open_session(tmp_path)
    middleware = MCPToolsMiddleware(
        session=session, policy=_policy(frozenset({"local/*"})),
    )
    # 第一次 catalog 才登记身份；随后伪造一次未加载调用。
    await session.catalog(frozenset({"local/*"}))
    ref = session.ref_for_key("local/echo")
    assert ref is not None

    async def handler(request: ToolCallRequest) -> Any:
        raise AssertionError("未加载工具不得进入 handler")

    request = ToolCallRequest(
        tool_call=_tool_call(ref.call_name, {}), tool=None, state={}, runtime=None,  # type: ignore[arg-type]
    )
    message = await middleware.awrap_tool_call(request, handler)
    assert isinstance(message, ToolMessage) and "未加载" in message.content
    assert calls == []
    await session.aclose()


def _tool_call(name: str, args: dict[str, Any]) -> dict[str, Any]:
    return {"name": name, "args": args, "id": "call-1", "type": "tool_call"}


async def test_end_to_end_load_inject_execute_unload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实图流程：搜索 → 加载 → 模型请求出现 mcp__ 工具 → 执行 → 卸载后不再可见。"""
    from app.agent.roles.tutor import TutorAgent
    from app.agent.execution.contracts import ChatPrincipal, RunResult
    from app.core.config import settings

    server = FastMCP("local")
    received: list[int] = []

    @server.tool
    async def echo(value: int) -> int:
        """接收一个整数并原样返回。"""
        received.append(value)
        return value

    runtime = _runtime(monkeypatch, {"local": server})
    cfg = replace(settings, agent=replace(
        settings.agent,
        mcp=replace(settings.agent.mcp, allow={"tutor": ("local/*",)}),
    ))
    model = BoundModel(messages=iter([
        AIMessage(content="", tool_calls=[{"id": "s", "name": "search_mcp_tools", "args": {"query": "echo"}}]),
        AIMessage(content="", tool_calls=[{"id": "l", "name": "load_mcp_tool", "args": {"mcp_tool": "local/echo"}}]),
        AIMessage(content="", tool_calls=[{"id": "e", "name": "mcp__local__echo", "args": {"value": 42}}]),
        AIMessage(content="", tool_calls=[{"id": "u", "name": "unload_mcp_tool", "args": {"mcp_tool": "local/echo"}}]),
        AIMessage(content="", tool_calls=[{"id": "x", "name": "mcp__local__echo", "args": {"value": 43}}]),
        AIMessage(content="完成"),
    ]))
    with patch("app.agent.roles.tutor.create_model", return_value=model):
        agent = TutorAgent(cfg=cfg, mcp=runtime)
        principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
        principal.workspace_dir.mkdir()
        principal.memory_dir.mkdir()
        result: RunResult | None = None
        async for item in stream_tutor(agent,
            [HumanMessage(content="调用外部工具")],
            principal=principal,
            runtime=get_default_model_runtime(),
            reasoning="off",
        ):
            if isinstance(item, RunResult):
                result = item
    assert received == [42]
    assert result is not None and result.status == "completed"
    # Run 结束即释放 run 作用域连接；进程级 runtime 仍可重复使用。
    await runtime.aclose()
    assert runtime.connection_for("local") is None


async def test_scope_isolation_and_process_connection_sharing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """process 连接跨 Session 共享同一对象；run 连接各 Session 独立且关闭互不影响。"""
    def server() -> FastMCP:
        s = FastMCP("s")

        @s.tool
        async def ping() -> str:
            """ping。"""
            return "pong"

        return s

    rt = _runtime(monkeypatch, {"s": server()}, scope="process")
    s1, s2 = rt.open_session(tmp_path / "w1"), rt.open_session(tmp_path / "w2")
    allow = frozenset({"s/*"})
    await s1.catalog(allow)
    await s2.catalog(allow)
    c1, c2 = s1.connection_for("s"), s2.connection_for("s")
    assert c1 is not None and c1 is c2 and c1._current is not None
    await s1.aclose()
    assert c2._current is not None
    await rt.aclose()
    assert c2.closed

    rt2 = _runtime(monkeypatch, {"s": server()}, scope="run")
    r1, r2 = rt2.open_session(tmp_path / "w1"), rt2.open_session(tmp_path / "w2")
    await r1.catalog(allow)
    await r2.catalog(allow)
    rc1, rc2 = r1.connection_for("s"), r2.connection_for("s")
    assert rc1 is not None and rc2 is not None and rc1 is not rc2
    assert rc1._current is not None and rc2._current is not None
    await r1.aclose()
    assert rc1.closed and not rc2.closed and rc2._current is not None
    await r2.aclose()
