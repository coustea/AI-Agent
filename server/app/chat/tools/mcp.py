"""从 MCP 配置文件动态加载 LangChain 工具，并展开启动环境注入的凭据。"""

import json
import os
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastmcp.mcp_config import MCPConfig
from langchain.mcp import MCPAdapter
from langchain_core.tools import BaseTool


DEFAULT_MCP_CONFIG = Path(__file__).resolve().parents[3] / "config" / "mcp.json"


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
        yield []
        return
    config = _expand_env(json.loads(path.read_text(encoding="utf-8")))

    if not isinstance(config, dict) or not isinstance(config.get("mcpServers"), dict):
        raise ValueError("MCP 配置必须包含 mcpServers 对象")

    # 空配置表示不启用 MCP 工具
    if not config["mcpServers"]:
        yield []
        return

    # 自动连接服务、发现工具并转换为 LangChain 工具
    async with MCPAdapter(MCPConfig.model_validate(config)) as adapter:
        yield await adapter.list_tools()
