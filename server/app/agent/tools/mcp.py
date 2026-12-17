"""从 MCP 配置文件动态加载 LangChain 工具，支持环境变量展开与断线自动重连。"""

from __future__ import annotations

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

from fastmcp.client.group import ClientGroup
from fastmcp.client.transports import StdioTransport
from fastmcp.mcp_config import MCPConfig
from langchain.mcp import MCPAdapter
from langchain_core.tools import BaseTool, StructuredTool
from loguru import logger

from app.agent.runtime.backend import minimal_shell_env
from app.core.config import SERVER_DIR
from app.core.logger import error_reason, log_exception

DEFAULT_MCP_CONFIG = SERVER_DIR / "config" / "mcp.json"

# 子进程/传输断开类错误的关键词特征：只对这类故障触发重连重试，业务异常不重试。
_RECOVERABLE_ERROR_HINTS = (
    "closed",
    "broken pipe",
    "eof",
    "connection reset",
    "not connected",
    "server disconnected",
    "process exited",
)


def _is_transport_error(exc: BaseException) -> bool:
    """判断异常是否属于可重连恢复的 MCP 传输/子进程断开故障。"""
    if isinstance(exc, (BrokenPipeError, ConnectionError, EOFError)):
        return True
    reason = error_reason(exc).lower()
    return any(hint in reason for hint in _RECOVERABLE_ERROR_HINTS)


@asynccontextmanager
async def _capture_stderr(name: str, transport: StdioTransport) -> AsyncIterator[None]:
    """通过官方传输参数接管子进程 stderr，逐行脱敏并与服务名称关联。"""
    # 用操作系统管道接管传输层日志写入，既保留厂商原始诊断，又能逐行绑定服务名。
    read_fd, write_fd = os.pipe()
    reader = asyncio.StreamReader()
    pipe, _ = await asyncio.get_running_loop().connect_read_pipe(
        partial(asyncio.StreamReaderProtocol, reader),
        os.fdopen(read_fd, "rb"),
    )
    writer = os.fdopen(write_fd, "w")
    transport.log_file = writer

    async def drain() -> None:
        """持续排空诊断管道，省略超长单行而不把凭据拆成无法脱敏的片段。"""
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        buffer = ""
        omitted = False
        while chunk := await reader.read(4096):
            # 增量解码并按换行切分；单行超过 8KB 直接标记省略，避免日志被超长行占满。
            for part in decoder.decode(chunk).splitlines(keepends=True):
                buffer += part
                if len(buffer) > 8192:
                    buffer, omitted = "", True
                if part.endswith(("\n", "\r")):
                    logger.bind(mcp_server=name).info(
                        "MCP 子进程诊断 {}",
                        "[超长单行已省略]" if omitted else buffer.rstrip(),
                    )
                    buffer, omitted = "", False
        # 进程退出时可能还有未换行的尾部内容，同样输出。
        if buffer or omitted:
            logger.bind(mcp_server=name).info(
                "MCP 子进程诊断 {}",
                "[超长单行已省略]" if omitted else buffer,
            )

    pump = asyncio.create_task(drain(), name=f"mcp-stderr:{name}")
    try:
        yield
    finally:
        # 关闭写端让子进程 stderr 读到 EOF，再等排空任务结束并关闭读端，避免任务悬挂。
        writer.close()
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
        # os.environ[...] 缺失时直接抛 KeyError，显式暴露配置问题而不是发送占位符。
        return re.sub(
            r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}",
            lambda match: os.environ[match.group(1)],
            value,
        )
    return value


def _load_mcp_config(path: Path) -> dict[str, Any] | None:
    """读取并校验 MCP 配置文件，未启用或服务列表为空时返回 None。"""
    if path == DEFAULT_MCP_CONFIG and not path.exists():
        # 默认配置缺失视为“未启用”，自定义路径缺失则让读取异常向上暴露配置错误。
        logger.info("MCP 未启用：配置文件不存在 path={}", path)
        return None
    config = _expand_env(json.loads(path.read_text(encoding="utf-8")))
    if not isinstance(config, dict) or not isinstance(config.get("mcpServers"), dict):
        raise ValueError("MCP 配置必须包含 mcpServers 对象")
    if not config["mcpServers"]:
        logger.info("MCP 未启用：服务列表为空 path={}", path)
        return None
    return config


class MCPManager:
    """管理 MCP 连接生命周期、代理工具包装以及传输断开后的单次自动重连。"""

    def __init__(self, path: Path | None = None, *, cwd: Path | None = None) -> None:
        """保存 MCP 配置文件路径、会话工作目录与连接状态。"""
        self.path = path or DEFAULT_MCP_CONFIG
        self.cwd = cwd.resolve() if cwd is not None else None
        self._config: dict[str, Any] | None = None
        self._stack: AsyncExitStack | None = None
        self._raw_tools: dict[str, BaseTool] = {}
        self._lock = asyncio.Lock()
        # 连接代次用于并发故障去重：同代多个工具同时断管时，仅首个进入锁的协程触发重连。
        self._generation = 0

    async def __aenter__(self) -> list[BaseTool]:
        """读取配置、按会话工作目录准备本地 stdio 服务并建立连接返回工具列表。"""
        self._config = _load_mcp_config(self.path)
        if self._config is None:
            return []
        for server in self._config["mcpServers"].values():
            if not isinstance(server, dict):
                continue
            transport = server.get("transport") or server.get("type") or "stdio"
            if transport != "stdio":
                continue
            # 本地 stdio MCP 以当前会话工作区为初始目录，仅注基础进程环境与配置声明变量。
            if self.cwd is not None:
                server["cwd"] = str(self.cwd)
            configured = server.get("env") if isinstance(server.get("env"), dict) else {}
            server["env"] = {**minimal_shell_env(), **configured}
        await self._connect()
        return [self._wrap_tool(tool) for tool in self._raw_tools.values()]

    async def __aexit__(self, *_: object) -> None:
        """优雅关闭当前持有的 MCP 客户端与诊断管道。"""
        async with self._lock:
            await self._close_locked()

    async def _close_locked(self) -> None:
        """在持锁状态下关闭当前连接栈。"""
        stack = self._stack
        # 先清空状态再关闭资源，关闭过程中抛错也不会留下已失效的连接栈引用。
        self._stack = None
        self._raw_tools = {}
        if stack is not None:
            servers = list((self._config or {}).get("mcpServers", {}))
            await stack.aclose()
            logger.info("MCP 连接已关闭 servers={}", servers)

    async def _connect(self) -> None:
        """按配置建立 MCP 连接、接管 stdio 诊断输出并发现可用工具。"""
        assert self._config is not None
        servers = list(self._config["mcpServers"])
        logger.info("MCP 开始连接 path={} servers={}", self.path, servers)
        # ClientGroup 统一管理多个 MCP Server；stdio 传输额外接管 stderr 输出。
        group = ClientGroup.from_config(MCPConfig.model_validate(self._config))
        stack = AsyncExitStack()
        try:
            for name, client in group.clients.items():
                if isinstance(client.transport, StdioTransport):
                    await stack.enter_async_context(_capture_stderr(name, client.transport))
                stack.push_async_callback(client.close)
            # MCPAdapter 把远端 MCP 工具转换为 LangChain 工具，随后逐个包装以支持重连。
            adapter = await stack.enter_async_context(MCPAdapter(group))
            tools = await adapter.list_tools()
        except Exception as exc:
            # 发现失败立即释放已建立的子进程连接，避免遗留孤儿进程。
            await stack.aclose()
            log_exception(
                exc,
                "MCP 工具发现失败 servers={}；原因：{}",
                servers,
                error_reason(exc),
            )
            raise
        self._stack = stack
        self._raw_tools = {tool.name: tool for tool in tools}
        # 成功建立新连接后递增代次，令仍在等待锁的旧故障协程跳过重复重连。
        self._generation += 1
        logger.info("MCP 工具发现完成 count={} tools={}", len(tools), list(self._raw_tools))

    async def reconnect(self, *, failed_generation: int) -> None:
        """在传输断开后重建 MCP 连接，同代并发故障只触发一次重连。"""
        async with self._lock:
            # 代次已变化说明其他并发协程已完成重连，直接跳过避免重复重启子进程。
            if self._generation != failed_generation or self._config is None:
                return
            logger.warning("检测到 MCP 连接异常，开始自动重连 path={}", self.path)
            await self._close_locked()
            await self._connect()

    async def invoke_tool(self, tool_name: str, kwargs: dict[str, Any]) -> Any:
        """调用底层 MCP 工具；遇传输中断时自动重连并重试一次。"""
        for attempt in range(2):
            # 记录调用开始时的连接代次；若失败后重连成功，代次会递增。
            generation = self._generation
            target = self._raw_tools.get(tool_name)
            if target is None:
                raise RuntimeError(f"MCP 工具当前不可用：{tool_name}")
            try:
                # 优先直接调用底层 coroutine：外层代理 StructuredTool 已校验参数，避免二次校验并原样透传 content_and_artifact 返回值。
                coroutine = getattr(target, "coroutine", None)
                if coroutine is not None:
                    return await coroutine(**kwargs)
                return await target.ainvoke(kwargs)
            except Exception as exc:
                # 仅在首次调用遇到可恢复传输断开时触发单次重连重试，其余业务异常直接上抛。
                if attempt == 0 and _is_transport_error(exc):
                    logger.warning(
                        "MCP 工具 {} 调用中断，尝试自动重连重试；原因：{}",
                        tool_name,
                        error_reason(exc),
                    )
                    await self.reconnect(failed_generation=generation)
                    continue
                raise

    def _wrap_tool(self, tool: BaseTool) -> BaseTool:
        """包装单个 MCP 工具以透传 Schema 并支持无感断线重连。"""
        tool_name = tool.name
        response_format = getattr(tool, "response_format", "content")

        async def _call(**kwargs: Any) -> Any:
            """转发工具参数至 MCPManager 执行并在断线时自愈重试。"""
            # 每次调用按名称重新查找当前连接下的底层工具，重连后自动指向新实例。
            return await self.invoke_tool(tool_name, kwargs)

        # 保留原工具名称、描述、参数 Schema 与响应格式，只替换执行入口。
        return StructuredTool(
            name=tool.name,
            description=tool.description,
            args_schema=tool.args_schema,
            response_format=response_format,
            metadata=getattr(tool, "metadata", None),
            coroutine=_call,
        )


@asynccontextmanager
async def load_mcp_tools(
    path: Path | None = None,
    *,
    cwd: Path | None = None,
) -> AsyncIterator[list[BaseTool]]:
    """读取配置、发现工具，并在上下文内维持当前会话工作区绑定的 MCP 连接。"""
    async with MCPManager(path, cwd=cwd) as tools:
        yield tools
