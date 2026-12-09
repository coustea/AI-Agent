"""从 MCP 配置文件动态加载 LangChain 工具，并展开启动环境注入的凭据。"""

import asyncio
import codecs
import json
import os
import re
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from functools import partial
from pathlib import Path
from typing import Any

from fastmcp.mcp_config import MCPConfig
from fastmcp.client.group import ClientGroup
from fastmcp.client.transports import StdioTransport
from langchain.mcp import MCPAdapter
from langchain_core.tools import BaseTool
from loguru import logger

from app.core.config import SERVER_DIR
from app.core.logger import error_reason, log_exception


DEFAULT_MCP_CONFIG = SERVER_DIR / "config" / "mcp.json"


@asynccontextmanager
async def _capture_stderr(name: str, transport: StdioTransport) -> AsyncIterator[None]:
    """通过官方传输参数接管子进程 stderr，逐行脱敏并与服务名称关联。"""
    read_fd, write_fd = os.pipe()
    reader = asyncio.StreamReader()
    pipe, _ = await asyncio.get_running_loop().connect_read_pipe(
        partial(asyncio.StreamReaderProtocol, reader), os.fdopen(read_fd, "rb"),
    )
    writer = os.fdopen(write_fd, "w")
    transport.log_file = writer

    async def drain() -> None:
        """持续排空诊断管道，省略超长单行而不把凭据拆成无法脱敏的片段。"""
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        buffer = ""
        omitted = False
        while chunk := await reader.read(4096):
            for part in decoder.decode(chunk).splitlines(keepends=True):
                buffer += part
                if len(buffer) > 8192:
                    buffer, omitted = "", True
                if part.endswith(("\n", "\r")):
                    logger.bind(mcp_server=name).info("MCP 子进程诊断 {}", "[超长单行已省略]" if omitted else buffer.rstrip())
                    buffer, omitted = "", False
        if buffer or omitted:
            logger.bind(mcp_server=name).info("MCP 子进程诊断 {}", "[超长单行已省略]" if omitted else buffer)

    pump = asyncio.create_task(drain(), name=f"mcp-stderr:{name}")
    try:
        yield
    finally:
        writer.close()
        # 客户端先关闭，再让管道处理已到达的尾部；读取端关闭后不会阻塞退出。
        await asyncio.sleep(0)
        pipe.close()
        await pump


def _expand_env(value: Any) -> Any:
    """递归展开配置中的 `${VAR}`，缺失的变量直接报错而不是发送占位符。"""
    if isinstance(value, dict):
        return {key: _expand_env(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_expand_env(item) for item in value]
    if isinstance(value, str):
        return re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", lambda match: os.environ[match.group(1)], value)
    return value


@asynccontextmanager
async def load_mcp_tools(
    path: Path = DEFAULT_MCP_CONFIG,
) -> AsyncIterator[list[BaseTool]]:
    """读取配置、发现工具，并在上下文内维持 MCP 连接。"""
    if path == DEFAULT_MCP_CONFIG and not path.exists():
        logger.info("MCP 未启用：配置文件不存在 path={}", path)
        yield []
        return
    config = _expand_env(json.loads(path.read_text(encoding="utf-8")))

    if not isinstance(config, dict) or not isinstance(config.get("mcpServers"), dict):
        raise ValueError("MCP 配置必须包含 mcpServers 对象")

    # 空配置表示不启用 MCP 工具
    if not config["mcpServers"]:
        logger.info("MCP 未启用：服务列表为空 path={}", path)
        yield []
        return

    # 自动连接服务、发现工具并转换为 LangChain 工具
    logger.info("MCP 开始连接 path={} servers={}", path, list(config["mcpServers"]))
    group = ClientGroup.from_config(MCPConfig.model_validate(config))
    async with AsyncExitStack() as stack:
        for name, client in group.clients.items():
            if isinstance(client.transport, StdioTransport):
                await stack.enter_async_context(_capture_stderr(name, client.transport))
            stack.push_async_callback(client.close)
        adapter = await stack.enter_async_context(MCPAdapter(group))
        try:
            tools = await adapter.list_tools()
        except Exception as exc:
            log_exception(
                exc, "MCP 工具发现失败 servers={}；原因：{}", list(config["mcpServers"]), error_reason(exc),
            )
            raise
        logger.info("MCP 工具发现完成 count={} tools={}", len(tools), [item.name for item in tools])
        yield tools
    logger.info("MCP 连接已关闭 servers={}", list(config["mcpServers"]))
