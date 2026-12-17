"""真实 stdio MCP 测试服务器：提供成功、业务错误、超时、崩溃、音频与结构化结果工具。"""

from __future__ import annotations

import asyncio
import base64
import os
from typing import Any

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.utilities.types import Audio, Image

mcp = FastMCP("fixture")


@mcp.tool
async def echo(value: int) -> int:
    """原样返回整数。"""
    return value


@mcp.tool
async def fail() -> str:
    """抛出业务错误，服务端以 isError=True 返回。"""
    raise ToolError("业务失败详情：参数不合法")


@mcp.tool
async def slow(seconds: float = 2.0) -> str:
    """等待指定秒数后返回，用于触发客户端超时。"""
    await asyncio.sleep(seconds)
    return "done"


@mcp.tool
async def crash() -> str:
    """立即终止服务器进程，模拟连接中断。"""
    os._exit(1)
    return "unreachable"


@mcp.tool
async def audio() -> Audio:
    """返回音频内容块，触发 LangChain Adapter 的内容转换失败。"""
    return Audio(data=b"RIFF....WAVEfmt ", format="wav")


@mcp.tool
async def structured(value: int) -> dict[str, Any]:
    """返回结构化结果。"""
    return {"value": value, "ok": True}


_PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


@mcp.tool
async def image() -> Image:
    """返回图片内容块，验证 Adapter 的图片转换能力被保留。"""
    return Image(data=_PNG_1X1, format="png")


if __name__ == "__main__":
    mcp.run(transport="stdio")
