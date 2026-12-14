"""验证 MCPManager 在底层子进程/传输断开时的自动重连、并发去重与异常透传。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from langchain_core.tools import StructuredTool

from app.agent.tools import mcp as mcp_mod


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

    monkeypatch.setattr(mcp_mod.ClientGroup, "from_config", lambda _cfg: FakeGroup())
    monkeypatch.setattr(mcp_mod, "MCPAdapter", FakeAdapter)

    async with mcp_mod.load_mcp_tools(config_file) as tools:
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
