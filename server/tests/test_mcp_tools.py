"""官方 MCPAdapter 生命周期、配置展开与真实传输验证。"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

from fastmcp import FastMCP
from langchain.mcp import MCPAdapter
from langchain_core.messages import ToolMessage
from langchain_core.tools import StructuredTool
from loguru import logger
from mcp.shared.exceptions import MCPError
import pytest

from app.agent.tools import mcp


@pytest.mark.parametrize("failure", [None, "start", "running", "close"])
async def test_application_closes_tasks_before_mcp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str | None,
) -> None:
    """正常退出或启动、运行、清理失败时，MCP 都会释放且排在任务清理之后。"""
    from app import main
    from app.services.runs import RunService

    events: list[str] = []

    @asynccontextmanager
    async def connect() -> AsyncIterator[list[Any]]:
        """记录连接生命周期，不连接外部 MCP。"""
        events.append("connect")
        try:
            yield []
        finally:
            events.append("disconnect")

    async def start(self: RunService) -> None:
        """模拟启动完成或失败。"""
        events.append("start")
        if failure == "start":
            raise RuntimeError("start failed")

    async def close(self: RunService) -> None:
        """模拟任务清理完成或失败。"""
        events.append("close")
        if failure == "close":
            raise RuntimeError("close failed")

    monkeypatch.setattr(main, "load_mcp_tools", connect)
    cfg = replace(main.settings, chat_workspace_dir=tmp_path / "work", memory_dir=tmp_path / "memory")
    monkeypatch.setattr(main, "settings", cfg)
    monkeypatch.setattr(main, "init_db", AsyncMock())
    monkeypatch.setattr(main, "close_db", AsyncMock())
    monkeypatch.setattr(RunService, "start", start)
    monkeypatch.setattr(RunService, "close", close)
    application = main.create_app()

    async def run() -> None:
        """运行应用生命周期，并按测试参数模拟运行期异常。"""
        async with application.router.lifespan_context(application):
            events.append("running")
            if failure == "running":
                raise RuntimeError("running failed")

    if failure is None:
        await run()
    else:
        with pytest.raises(RuntimeError, match=f"{failure} failed"):
            await run()
    expected = ["connect", "start"]
    if failure != "start":
        expected.append("running")
    # 启动前已经注册关闭回调，启动中途失败也必须先回收任务再断开 MCP。
    assert events == [*expected, "close", "disconnect"]
    main.init_db.assert_awaited_once()
    main.close_db.assert_awaited_once()


@pytest.mark.asyncio
async def test_official_adapter_success_error_and_cleanup() -> None:
    """真实进程内 MCP 返回结构化产物及模型可见错误，并关闭连接。"""
    server = FastMCP("local-test")

    @server.tool
    async def echo(value: int) -> dict[str, int]:
        """返回输入，负数触发服务端错误。"""
        if value < 0:
            raise ValueError("negative value")
        return {"value": value}

    async with MCPAdapter(server) as adapter:
        tool = (await adapter.list_tools())[0]
        success = await tool.ainvoke({"type": "tool_call", "id": "success", "name": tool.name, "args": {"value": 2}})
        assert isinstance(success, ToolMessage)
        assert success.artifact == {"structured_content": {"value": 2}}
        failure = await tool.ainvoke({"type": "tool_call", "id": "failure", "name": tool.name, "args": {"value": -1}})
        assert failure.status == "error"
    assert not adapter.client.is_connected()


@pytest.mark.asyncio
async def test_bad_config_and_missing_credentials(tmp_path: Path) -> None:
    """无效配置和缺失的 `${VAR}` 凭据都不会被静默忽略。"""
    path = tmp_path / "mcp.json"
    path.write_text("{}")
    with pytest.raises(ValueError, match="mcpServers"):
        async with mcp.load_mcp_tools(path):
            pytest.fail("invalid config accepted")
    path.write_text(json.dumps({"mcpServers": {"remote": {"url": "https://example.com/mcp", "headers": {"Authorization": "Bearer ${MCP_MISSING_TEST_TOKEN}"}}}}))
    with pytest.raises(KeyError):
        async with mcp.load_mcp_tools(path):
            pytest.fail("missing credential accepted")


@pytest.mark.asyncio
async def test_empty_server_config_disables_tools(tmp_path: Path) -> None:
    """空 `mcpServers` 表示不启用 MCP，不建立任何连接。"""
    path = tmp_path / "mcp.json"
    path.write_text(json.dumps({"mcpServers": {}}))
    async with mcp.load_mcp_tools(path) as tools:
        assert tools == []


@pytest.mark.asyncio
@pytest.mark.parametrize("agent_name", ["tutor", "worker"])
async def test_agents_load_skills_and_call_real_mcp(
    tmp_path: Path, agent_name: str,
) -> None:
    """主代理直调或委派局部模块时，均可加载技能、经真实 MCP 协议调用并归属轨迹。"""
    from dataclasses import replace

    from langchain_core.messages import AIMessage, HumanMessage

    from app.agent.roles.tutor import TutorAgent
    from app.agent.runtime.contracts import ChatPrincipal, RunOutcome, StreamEvent
    from app.agent.runtime.backend import build_backend
    from app.core.config import settings
    from tests.test_chat_middleware import BoundModel

    server = FastMCP("agent-capability-test")
    received: list[int] = []

    @server.tool
    async def external_metric(value: int) -> dict[str, int]:
        """记录真实 MCP 请求并返回结构化数值。"""
        received.append(value)
        return {"value": value}

    skills = tmp_path / "skills"
    skill = skills / "metric-reader" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text(
        "---\nname: metric-reader\ndescription: 外部指标读取模块的校验流程。\n---\n读取指标后核对数值。",
    )
    responses = [
        AIMessage(content="", tool_calls=[{
            "id": "read-skill", "name": "read_file", "args": {"file_path": "/skills/metric-reader/SKILL.md"},
        }]),
        AIMessage(content="", tool_calls=[{
            "id": "metric", "name": "external_metric", "args": {"value": 42},
        }]),
        AIMessage(content="数值已获取"),
    ]
    if agent_name == "worker":
        responses.insert(0, AIMessage(content="", tool_calls=[{
            "id": "delegate", "name": "task",
            "args": {
                "subagent_type": "worker",
                "description": "只完成指标读取模块，按 metric-reader 技能读取并返回数值，由我分析和交付。",
            },
        }]))
        responses.append(AIMessage(content="数值已获取"))
    model = BoundModel(messages=iter(responses))
    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2, role='tutor')
    cfg = replace(settings, skills_dir=skills, agent=replace(
        settings.agent, tutor_mcp_tools=("external_metric",) if agent_name == "tutor" else (),
    ))
    with patch("app.agent.roles.tutor.build_chat_model", return_value=model):
        agent = TutorAgent(cfg=cfg)
    outcome: RunOutcome | None = None
    events = []
    async with MCPAdapter(server) as adapter:
        agent.mcp_tools = await adapter.list_tools()
        async for item in agent.stream_run([HumanMessage(content='获取外部指标')], principal=principal):
            if isinstance(item, RunOutcome):
                outcome = item
            elif isinstance(item, StreamEvent):
                events.append((item.name, item.data))
    assert received == [42]
    assert outcome is not None and outcome.final_message.content == "数值已获取"
    expected_parent = "delegate" if agent_name == "worker" else None
    assert any(
        name == "progress" and payload["name"] == "read_file"
        and payload["agent"] == agent_name and payload["state"] == "completed"
        and payload["parent_call_id"] == expected_parent
        for name, payload in events
    )
    assert any(
        name == "progress" and payload["name"] == "external_metric"
        and payload["agent"] == agent_name and payload["state"] == "completed"
        and payload["parent_call_id"] == expected_parent
        for name, payload in events
    )
    assert any(
        name == "progress" and payload["name"] == "external_metric"
        and payload["state"] == "completed"
        for name, payload in events
    )


@pytest.mark.skipif(os.getenv("RUN_MCP_INTEGRATION") != "1", reason="显式启用真实 npm/AntV 渲染集成")
@pytest.mark.asyncio
async def test_antv_real_stdio_flow_and_pie_tools() -> None:
    """真实 stdio 渲染流程图、饼图和折线图，工具成功返回且错误参数可见。"""
    async with mcp.load_mcp_tools() as tools:
        by_name = {tool.name: tool for tool in tools}
        inputs: dict[str, dict[str, Any]] = {
            "generate_flow_diagram": {"data": {"nodes": [{"name": "Jobs"}, {"name": "Worker Pool"}, {"name": "Results"}], "edges": [{"source": "Jobs", "target": "Worker Pool"}, {"source": "Worker Pool", "target": "Results"}]}},
            "generate_pie_chart": {"data": [{"category": "running", "value": 4}, {"category": "idle", "value": 2}], "title": "Go Worker Pool"},
            "generate_line_chart": {"data": [{"time": "2022", "value": 10}, {"time": "2023", "value": 12}, {"time": "2024", "value": 15}], "title": "MCP integration test"},
        }
        for name, args in inputs.items():
            tool = by_name[f"antv_chart_{name}"]
            message = await tool.ainvoke({"type": "tool_call", "id": name, "name": name, "args": args})
            assert message.status == "success"
        with pytest.raises(MCPError, match="nodes"):
            await by_name["antv_chart_generate_flow_diagram"].ainvoke({"type": "tool_call", "id": "invalid", "name": "antv_chart_generate_flow_diagram", "args": {}})


@pytest.mark.asyncio
async def test_real_streamable_http_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """通过真实 HTTP 连接发现并调用工具，验证配置中的凭据注入。"""
    import asyncio
    import socket

    from fastmcp.server.dependencies import get_http_headers
    import uvicorn

    server = FastMCP("remote-test")

    @server.tool
    async def credential_seen() -> bool:
        """确认请求携带指定测试凭据。"""
        return get_http_headers().get("x-mcp-test") == "injected"

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    application = server.http_app(path="/mcp", transport="streamable-http")
    http_server = uvicorn.Server(uvicorn.Config(application, log_level="error", lifespan="on"))
    serving = asyncio.create_task(http_server.serve(sockets=[sock]))
    try:
        async with asyncio.timeout(5):
            while not http_server.started:
                if serving.done():
                    await serving
                await asyncio.sleep(0.01)
        monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
        monkeypatch.setenv("MCP_TEST_HEADER", "injected")
        config = tmp_path / "mcp.json"
        config.write_text(json.dumps({"mcpServers": {"remote": {"url": f"http://127.0.0.1:{port}/mcp", "transport": "streamable-http", "headers": {"X-MCP-Test": "${MCP_TEST_HEADER}"}}}}))
        async with mcp.load_mcp_tools(config) as tools:
            result = await tools[0].ainvoke({"type": "tool_call", "id": "http", "name": tools[0].name, "args": {}})
            assert result.status == "success"
            assert result.artifact == {"structured_content": {"result": True}}
    finally:
        http_server.should_exit = True
        await asyncio.wait_for(serving, timeout=5)
        sock.close()


@pytest.mark.asyncio
async def test_antv_protocol_error_is_model_visible() -> None:
    """AntV 实际返回的 JSON-RPC 错误应成为可修正的 ToolMessage。"""
    from langchain.agents.middleware.types import ToolCallRequest

    from langchain.agents.middleware import ToolErrorMiddleware
    from app.agent.runtime.errors import format_tool_error

    request = ToolCallRequest(tool_call={"id": "bad", "name": "generate_flow_diagram", "args": {}}, tool=None, state={}, runtime=None)

    async def fail(request: ToolCallRequest) -> ToolMessage:
        """模拟实测的 AntV 缺失 data 参数错误。"""
        raise MCPError(code=-32603, message="Cannot read properties of undefined (reading nodes)")

    message = await ToolErrorMiddleware(on_error=format_tool_error).awrap_tool_call(request, fail)
    assert message.status == "error"
    assert message.tool_call_id == "bad"
    assert "nodes" in str(message.content)


async def test_stdio_diagnostics_are_named_and_redacted(tmp_path: Path) -> None:
    """真实 stdio 子进程的诊断进入应用日志，保留服务名称并隐藏凭据。"""
    import sys
    from app.core.config import settings
    from app.core.logger import setup_logger

    script = tmp_path / "mcp_server.py"
    script.write_text('''import sys
from fastmcp import FastMCP
server = FastMCP("logging-test")
@server.tool
async def ping() -> str:
    """返回测试回执。"""
    print("audit child diagnostic Authorization: Bearer private-mcp-token", file=sys.stderr, flush=True)
    return "pong"
server.run(transport="stdio", show_banner=False)
''')
    config = tmp_path / "mcp.json"
    config.write_text(json.dumps({"mcpServers": {"audit-child": {"command": sys.executable, "args": [str(script)]}}}))
    path = setup_logger(tmp_path / "logs", settings.logging)
    try:
        async with mcp.load_mcp_tools(config) as tools:
            response = await tools[0].ainvoke({"type": "tool_call", "id": "ping", "name": tools[0].name, "args": {}})
            assert response.status == "success" and "pong" in str(response.content)
    finally:
        await logger.complete()
        setup_logger(settings.logs_dir, settings.logging)
    text = path.read_text()
    assert "audit child diagnostic" in text and "mcp_server=audit-child" in text
    assert "private-mcp-token" not in text and "[redacted]" in text


async def test_mcp_manager_auto_reconnects_on_transport_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """单次传输中断自动触发重连并重试成功；并发故障同代仅重连一次；业务异常不触发重连。"""
    config_file = tmp_path / "mcp.json"
    config_file.write_text(
        json.dumps({"mcpServers": {"demo": {"command": "echo", "args": ["ok"], "transport": "stdio"}}}),
        encoding="utf-8",
    )

    connect_count = 0
    closed_count = 0

    class FakeClient:
        """模拟 MCP 客户端连接对象。"""

        transport = object()

        async def close(self) -> None:
            """记录关闭次数。"""
            nonlocal closed_count
            closed_count += 1

    class FakeGroup:
        """模拟 MCP 客户端组。"""

        def __init__(self) -> None:
            """挂载单个模拟客户端。"""
            self.clients = {"demo": FakeClient()}

    class FakeAdapter:
        """模拟 MCPAdapter 工具发现，首代连接首次调用抛出断管错误，重连后恢复正常。"""

        def __init__(self, _group: Any) -> None:
            """记录当前连接代次。"""
            nonlocal connect_count
            connect_count += 1
            self.generation = connect_count

        async def __aenter__(self) -> FakeAdapter:
            """进入模拟适配器上下文。"""
            return self

        async def __aexit__(self, *args: Any) -> None:
            """退出模拟适配器上下文。"""

        async def list_tools(self) -> list[StructuredTool]:
            """返回绑定当前连接代次的模拟工具。"""
            gen = self.generation

            async def run_chart(topic: str) -> str:
                """模拟图表工具：首代模拟子进程崩溃，重连后返回结果，非法输入抛 ValueError。"""
                if topic == "bad":
                    raise ValueError("invalid chart topic")
                if gen == 1:
                    raise BrokenPipeError("stdio pipe closed")
                return f"chart:{topic}:gen{gen}"

            return [StructuredTool.from_function(coroutine=run_chart, name="draw_chart", description="画图")]

    monkeypatch.setattr(mcp.ClientGroup, "from_config", lambda _cfg: FakeGroup())
    monkeypatch.setattr(mcp, "MCPAdapter", FakeAdapter)

    async with mcp.load_mcp_tools(config_file) as tools:
        assert len(tools) == 1
        tool = tools[0]
        assert connect_count == 1

        # 并发两次调用同时遇到 gen=1 断管，应合并为仅 1 次重连且均成功返回 gen=2 结果
        res_a, res_b = await asyncio.gather(
            tool.ainvoke({"topic": "cpu"}),
            tool.ainvoke({"topic": "mem"}),
        )
        assert res_a == "chart:cpu:gen2"
        assert res_b == "chart:mem:gen2"
        assert connect_count == 2
        assert closed_count == 1

        # 业务参数错误不应触发重连
        with pytest.raises(ValueError, match="invalid chart topic"):
            await tool.ainvoke({"topic": "bad"})
        assert connect_count == 2

    assert closed_count == 2
