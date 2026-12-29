"""MCP 运行时：不可变 Server 定义、按代连接状态机、目录与 Run 会话生命周期。"""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import json
import os
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any, Literal

from fastmcp import Client
from fastmcp.client.transports import StdioTransport
from fastmcp.mcp_config import MCPConfig, StdioMCPServer, RemoteMCPServer
from langchain.agents.middleware.types import ToolCallRequest
from langchain.mcp import as_langchain_tool
from langchain_core.messages import ToolMessage
from langchain_core.messages.content import create_text_block
from langchain_core.tools import BaseTool, ToolException
from langgraph.errors import GraphBubbleUp
from langgraph.types import Command
from loguru import logger
from mcp import MCPError
from mcp_types import CONNECTION_CLOSED, REQUEST_TIMEOUT
from pydantic import ValidationError

from app.agent.sandbox import SandboxPolicy, minimal_shell_env, wrap_exec_command
from app.config.config import AppSettings, SERVER_DIR
from app.core.logger import error_reason, redact_log

DEFAULT_MCP_CONFIG = SERVER_DIR / "config" / "mcp.json"

Scope = Literal["run", "process"]

# Server 名称进入 `server/tool` key，必须不含 '/'；工具名同理（见 _TOOL_NAME）。
_SERVER_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
# 与安装版 mcp 2.3.0 的 TOOL_NAME_REGEX 一致；但 SDK 仅告警不强制，故登记时由我方过滤。
_TOOL_NAME = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_ENV = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_UNSAFE_CALL = re.compile(r"[^A-Za-z0-9_-]")

MAX_DESCRIPTION_CHARS = 1024
MAX_TOOL_SCHEMA_BYTES = 16 * 1024
# 本地 SDK 生成的“连接关闭 / 请求超时”错误码；与任何服务端 JSON-RPC 应答无对应关系。
_LOCAL_ERROR_CODES = frozenset({CONNECTION_CLOSED, REQUEST_TIMEOUT})
# 健康探测的绝对上限（秒）：探测只用于决定是否退役连接，不能拖住工具回执。
_HEALTH_PROBE_TIMEOUT = 5.0


class MCPConfigError(ValueError):
    """mcp.json 的文件级错误：无法据此构造可用运行时，应使应用启动失败。"""


@dataclass(frozen=True)
class MCPPolicy:
    """单次 Run 内共享的 MCP 授权与加载预算。"""

    allow: frozenset[str]
    max_loaded: int
    max_schema_bytes: int


def mcp_policy_for(cfg: AppSettings) -> MCPPolicy | None:
    """读取 MCP 授权；未配置任何授权时返回 None。"""
    allow = frozenset(cfg.agent.mcp.allow)
    if not allow:
        return None
    return MCPPolicy(
        allow=allow,
        max_loaded=cfg.agent.mcp.max_loaded,
        max_schema_bytes=cfg.agent.mcp.max_schema_bytes,
    )


class MCPServerClosed(RuntimeError):
    """连接所属作用域已经关闭，不再接受新的调用。"""


def _error_detail(exc: BaseException) -> str:
    """返回脱敏后的异常链摘要（含底层 cause），仅用于日志诊断，不得直接进入模型上下文。"""
    return redact_log(error_reason(exc))[:800]


def _error_kind(exc: BaseException) -> str:
    """返回可安全进入模型上下文的异常类型名，不含消息正文、URL 或凭据。"""
    if isinstance(exc, MCPError):
        return f"{type(exc).__name__}(code={exc.code})"
    return type(exc).__name__


def _error_tool_message(call: dict[str, Any], content: str) -> ToolMessage:
    """构造与当前动态工具调用配对的历史错误回执。"""
    return ToolMessage(
        content=content,
        name=call["name"],
        tool_call_id=call.get("id"),
        status="error",
    )


def _expand_env(value: Any, *, allow_workspace: bool) -> Any:
    """递归展开 `${VAR}`；run 作用域保留 `${WORKSPACE}` 到建连时替换，process 作用域不允许它。"""

    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name == "WORKSPACE":
            if allow_workspace:
                return match.group(0)
            raise KeyError("WORKSPACE")
        return os.environ[name]

    if isinstance(value, dict):
        return {key: _expand_env(item, allow_workspace=allow_workspace) for key, item in value.items()}
    if isinstance(value, list):
        return [_expand_env(item, allow_workspace=allow_workspace) for item in value]
    if isinstance(value, str):
        return _ENV.sub(replace, value)
    return value


def _substitute_workspace(text: str, workspace: Path) -> str:
    """把字符串中的 `${WORKSPACE}` 替换成本次会话工作区绝对路径。"""
    return text.replace("${WORKSPACE}", str(workspace))


def _contains_workspace(value: Any) -> bool:
    """判断任意 JSON 值中是否仍残留 `${WORKSPACE}` 占位符。"""
    if isinstance(value, dict):
        return any(_contains_workspace(item) for item in value.values())
    if isinstance(value, list):
        return any(_contains_workspace(item) for item in value)
    return isinstance(value, str) and "${WORKSPACE}" in value


def _reject_unsupported_workspace(body: dict[str, Any], allowed: frozenset[str]) -> None:
    """拒绝把 `${WORKSPACE}` 放在建连时不会替换的字段，避免占位符静默进入 transport。"""
    for key, value in body.items():
        if key not in allowed and _contains_workspace(value):
            raise ValueError(f"字段 {key} 不支持 ${{WORKSPACE}}")


def _schema_bytes(schema: Any) -> int:
    """按紧凑 JSON 的 UTF-8 字节数计量 inputSchema；这是近似预算，不含最终请求中的包装与元数据。"""
    return len(json.dumps(schema, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


@dataclass(frozen=True)
class MCPServerSpec:
    """一个校验通过的 Server 的不可变定义：只存配置，不存已构造的 transport/Client。"""

    name: str
    scope: Scope
    server: StdioMCPServer | RemoteMCPServer
    timeout: float | None

    def build_client(
        self,
        workspace: Path | None,
        *,
        sandbox_policy: SandboxPolicy | None = None,
    ) -> Client[Any]:
        """在连接建立时构造 Client；run 作用域注入会话工作区环境、cwd 与 OS 级沙箱。"""
        body = self.server
        if isinstance(body, StdioMCPServer):
            args = list(body.args)
            base_env = (
                sandbox_policy.shell_env()
                if sandbox_policy is not None
                else minimal_shell_env(workspace)
            )
            env: dict[str, Any] = {**base_env, **(body.env or {})}
            cwd = body.cwd
            command = body.command
            if workspace is not None:
                args = [_substitute_workspace(item, workspace) for item in args]
                env = {
                    key: _substitute_workspace(value, workspace) if isinstance(value, str) else value
                    for key, value in env.items()
                }
                cwd = str(workspace)
            if sandbox_policy is not None:
                wrapped = wrap_exec_command([command, *args], sandbox_policy)
                command, args = wrapped[0], wrapped[1:]
            body = body.model_copy(update={"command": command, "args": args, "env": env, "cwd": cwd})
        elif isinstance(body, RemoteMCPServer) and workspace is not None:
            body = body.model_copy(update={
                "url": _substitute_workspace(body.url, workspace),
                "headers": {
                    key: _substitute_workspace(value, workspace)
                    for key, value in body.headers.items()
                },
            })
        return Client(body.to_transport(), mode="auto", timeout=self.timeout)


@dataclass(frozen=True)
class MCPToolRef:
    """MCP 工具身份：server/tool key 为结构化身份，call_name 为模型可见的稳定名称。"""

    server: str
    key: str
    call_name: str


@dataclass(frozen=True)
class MCPToolInfo:
    """某代目录中的一项：身份、描述、可执行工具与近似字节预算（描述 + inputSchema）来自同一代发现结果。"""

    ref: MCPToolRef
    description: str
    tool: BaseTool
    size_bytes: int


class _ToolNames:
    """进程级名称分配表：只维护稳定身份与模型可见名，不保存目录/描述。"""

    def __init__(self) -> None:
        self._refs_by_key: dict[str, MCPToolRef] = {}
        self._call_to_key: dict[str, str] = {}

    def register(self, server: str, name: str) -> MCPToolRef:
        """为 server/name 分配稳定且全局唯一的身份与模型可见名；重复调用返回同一身份。"""
        key = f"{server}/{name}"
        existing = self._refs_by_key.get(key)
        if existing is not None:
            return existing
        stem = f"mcp__{_UNSAFE_CALL.sub('_', server)}__{_UNSAFE_CALL.sub('_', name)}"[:64]
        candidate, index = stem, 2
        while candidate in self._call_to_key:
            suffix = f"_{index}"
            candidate = f"{stem[:64 - len(suffix)]}{suffix}"
            index += 1
        ref = MCPToolRef(server=server, key=key, call_name=candidate)
        self._refs_by_key[key] = ref
        self._call_to_key[candidate] = key
        return ref

    def ref_for_key(self, key: str) -> MCPToolRef | None:
        """按 server/tool key 获取身份；命名表只增不删，因此这里不代表工具仍在目录中。"""
        return self._refs_by_key.get(key)

    def ref_for_call(self, call_name: str) -> MCPToolRef | None:
        """按模型可见名获取身份；未知名称返回 None。"""
        key = self._call_to_key.get(call_name)
        return self._refs_by_key.get(key) if key is not None else None


@dataclass
class _Generation:
    """一代连接：Client、常驻外层上下文与目录同时产生、同时失效；退役后等在途调用清零再关闭。"""

    number: int
    client: Client[Any]
    stack: AsyncExitStack
    entries: dict[str, MCPToolInfo]
    inflight: int = 0
    retired: bool = False
    close_task: asyncio.Task[None] | None = None
    closed_event: asyncio.Event = field(default_factory=asyncio.Event)


class _ServerConnection:
    """单个 Server 的连接：单飞建连、按代交付、排水清零后关闭，旧代关闭完成才允许建新代。"""

    def __init__(
        self,
        spec: MCPServerSpec,
        workspace: Path | None,
        names: _ToolNames,
        *,
        sandbox_policy: SandboxPolicy | None = None,
    ) -> None:
        self.spec = spec
        self._workspace = workspace
        self._sandbox_policy = sandbox_policy
        self._names = names
        self._lock = asyncio.Lock()
        self._current: _Generation | None = None
        self._draining: _Generation | None = None
        self._closed = False
        self._number = 0

    @property
    def closed(self) -> bool:
        """连接作用域是否已关闭（关闭后拒绝任何新调用）。"""
        return self._closed

    async def ensure(self) -> _Generation:
        """取得当前代；没有则等待旧代排水关闭后单飞建立，不登记在途调用。"""
        return await self._obtain(leased=False)

    @asynccontextmanager
    async def lease(self) -> AsyncIterator[_Generation]:
        """一次工具调用的代许可：进入时登记在途调用，退出时归还；退役代清零后关闭。"""
        generation = await self._obtain(leased=True)
        try:
            yield generation
        finally:
            await self._release(generation)

    async def _obtain(self, *, leased: bool) -> _Generation:
        """锁内取当前代（必要时建连）；leased 时登记在途调用，旧代排水期间等待其关闭。"""
        while True:
            async with self._lock:
                if self._closed:
                    raise MCPServerClosed(self.spec.name)
                if self._current is not None:
                    if leased:
                        self._current.inflight += 1
                    return self._current
                draining = self._draining
                if draining is None:
                    generation = await self._open_generation()
                    self._current = generation
                    if leased:
                        generation.inflight += 1
                    return generation
            await draining.closed_event.wait()

    async def _release(self, generation: _Generation) -> None:
        """归还在途调用；退役代在途清零后调度关闭（关闭任务不持状态锁）。"""
        async with self._lock:
            generation.inflight -= 1
            if generation.retired and generation.inflight == 0:
                self._schedule_close(generation)

    def retire(self, generation: _Generation) -> None:
        """同步退役一代：摘除当前代并标记；在途清零后关闭，关闭完成前不会建立新代。"""
        if generation.retired:
            return
        generation.retired = True
        if self._current is generation:
            self._current = None
            self._draining = generation
        if generation.inflight == 0:
            self._schedule_close(generation)

    def _schedule_close(self, generation: _Generation) -> None:
        """为一代调度一次后台关闭（幂等）；任务引用挂在代上，关闭完成会清除排水标记并唤醒等待者。"""
        if generation.close_task is None:
            generation.close_task = asyncio.create_task(self._close_generation(generation))

    async def _close_generation(self, generation: _Generation) -> None:
        """关闭一代外层上下文（不持状态锁），清理失败只记录；完成后清除排水标记并唤醒等待者。"""
        try:
            await generation.stack.aclose()
        except BaseException as exc:
            logger.bind(mcp_server=self.spec.name).warning(
                "MCP 连接关闭异常：{}", _error_detail(exc),
            )
        finally:
            async with self._lock:
                if self._draining is generation:
                    self._draining = None
                generation.closed_event.set()

    async def probe(self, generation: _Generation) -> bool:
        """健康探测：重新 list_tools 判断该代是否仍可用；只决定连接回收，不改变调用结果分类。"""
        timeout = min(self.spec.timeout or _HEALTH_PROBE_TIMEOUT, _HEALTH_PROBE_TIMEOUT)
        try:
            await asyncio.wait_for(generation.client.list_tools(cache_mode="bypass"), timeout=timeout)
        except Exception as exc:
            logger.bind(mcp_server=self.spec.name).warning(
                "MCP 连接健康探测失败：{}", _error_detail(exc),
            )
            return False
        return True

    async def refresh(self) -> _Generation:
        """主动刷新：退役当前代并等待排水关闭完成，再建立新代并重新 list_tools。"""
        async with self._lock:
            old = self._current
            if old is not None:
                self.retire(old)
        return await self.ensure()

    async def aclose(self) -> None:
        """关闭连接作用域：拒绝新调用、退役当前代，并等待在途调用清零与旧代关闭完成；幂等。"""
        async with self._lock:
            self._closed = True
            old = self._current
        if old is not None:
            self.retire(old)
        while (draining := self._draining) is not None:
            await draining.closed_event.wait()

    async def _open_generation(self) -> _Generation:
        """建连并发现：建连/list_tools 失败为 server 级；清理失败不覆盖原始异常。"""
        client = self.spec.build_client(self._workspace, sandbox_policy=self._sandbox_policy)
        stack = AsyncExitStack()
        try:
            if isinstance(client.transport, StdioTransport):
                await stack.enter_async_context(_capture_stderr(self.spec.name, client.transport))
            await stack.enter_async_context(client)
            raw = await client.list_tools()
            entries = await self._build_entries(client, raw)
        except BaseException:
            with contextlib.suppress(BaseException):
                await stack.aclose()
            raise
        self._number += 1
        return _Generation(self._number, client, stack, entries)

    async def _build_entries(self, client: Client[Any], raw: list[Any]) -> dict[str, MCPToolInfo]:
        """逐项转换目录：名字不合规、Schema 超限或转换异常只跳过该工具，不影响同 Server 其它工具。"""
        out: dict[str, MCPToolInfo] = {}
        for item in raw:
            try:
                name = getattr(item, "name", "")
                if not isinstance(name, str) or not _TOOL_NAME.fullmatch(name):
                    raise ValueError(f"工具名不符合登记白名单：{name!r}")
                description = cap_text(getattr(item, "description", None) or "", MAX_DESCRIPTION_CHARS)
                schema = getattr(item, "input_schema", None)
                schema_size = _schema_bytes(schema)
                if schema_size > MAX_TOOL_SCHEMA_BYTES:
                    raise ValueError(f"inputSchema 超过 {MAX_TOOL_SCHEMA_BYTES} 字节")
                ref = self._names.register(self.spec.name, name)
                base = await as_langchain_tool(item, client)
                # 显式接管错误处理：只有服务端 isError 结果才转成错误 ToolMessage，
                # 传输/超时/协议/转换异常一律原样上抛，由 Middleware 分类与回收连接。
                base = base.model_copy(update={
                    "name": ref.call_name,
                    "description": description,
                    "handle_tool_error": _handle_tool_error,
                })
                out[ref.key] = MCPToolInfo(
                    ref=ref,
                    description=description,
                    tool=base,
                    size_bytes=len(description.encode("utf-8")) + schema_size,  # 近似预算：描述 + inputSchema
                )
            except Exception as exc:
                logger.bind(mcp_server=self.spec.name).warning(
                    "跳过不可用的 MCP 工具 {}：{}",
                    getattr(item, "name", "?"), _error_detail(exc),
                )
        return out


def cap_text(text: str, limit: int) -> str:
    """把文本压缩为单行并截断到上限（用于描述进入模型/日志前）。"""
    compact = " ".join(text.split())
    return compact if len(compact) <= limit else compact[: limit - 1] + "…"


def _handle_tool_error(error: ToolException) -> list[Any]:
    """只把服务端 isError 结果转回模型可见内容块；其它 ToolException 原样抛出并保留 cause。"""
    content = getattr(error, "tool_content", None)
    if content is None:
        raise error
    return list(content) or [create_text_block(text=str(error))]


@asynccontextmanager
async def _capture_stderr(name: str, transport: StdioTransport) -> AsyncIterator[None]:
    """接管 stdio 传输的 stderr：按行脱敏输出、单行超长省略，并在退出时关闭管道。"""
    read_fd, write_fd = os.pipe()
    reader = asyncio.StreamReader()
    pipe, _ = await asyncio.get_running_loop().connect_read_pipe(
        partial(asyncio.StreamReaderProtocol, reader), os.fdopen(read_fd, "rb"),
    )
    writer = os.fdopen(write_fd, "w")
    transport.log_file = writer

    async def drain() -> None:
        """持续排空诊断管道，避免子进程阻塞；超长单行不输出以免携带未脱敏片段。"""
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        buffer = ""
        omitted = False
        while chunk := await reader.read(4096):
            for part in decoder.decode(chunk).splitlines(keepends=True):
                buffer += part
                if len(buffer) > 8192:
                    buffer, omitted = "", True
                if part.endswith(("\n", "\r")):
                    logger.bind(mcp_server=name).info(
                        "MCP 子进程诊断 {}", "[超长单行已省略]" if omitted else buffer.rstrip(),
                    )
                    buffer, omitted = "", False
        if buffer or omitted:
            logger.bind(mcp_server=name).info(
                "MCP 子进程诊断 {}", "[超长单行已省略]" if omitted else buffer,
            )

    pump = asyncio.create_task(drain(), name=f"mcp-stderr:{name}")
    try:
        yield
    finally:
        writer.close()
        await asyncio.sleep(0)
        pipe.close()
        await pump


def _parse_servers(raw: dict[str, Any]) -> list[MCPServerSpec]:
    """逐 Server 解析校验：文件级错误抛出，单 Server 错误只跳过该 Server 并记录日志。"""
    if not isinstance(raw, dict) or not isinstance(raw.get("mcpServers"), dict):
        raise MCPConfigError("mcp.json 必须包含 mcpServers 对象")
    specs: list[MCPServerSpec] = []
    for name, body in raw["mcpServers"].items():
        if not isinstance(name, str) or not _SERVER_NAME.fullmatch(name) or not isinstance(body, dict):
            logger.error("跳过非法 MCP Server 定义 name={}", name)
            continue
        scope = body.get("scope", "run")
        if scope not in ("run", "process"):
            logger.error("跳过 MCP Server {}：scope 只能是 run/process，实际 {}", name, scope)
            continue
        cleaned = {key: value for key, value in body.items() if key != "scope"}
        if cleaned.get("auth") is not None:
            logger.error("跳过 MCP Server {}：v1 不支持 OAuth", name)
            continue
        try:
            expanded = _expand_env(cleaned, allow_workspace=(scope == "run"))
            parsed = MCPConfig.model_validate({"mcpServers": {name: expanded}}).mcpServers[name]
        except (KeyError, ValidationError, ValueError) as exc:
            logger.error("跳过无效 MCP Server {}：{}", name, _error_detail(exc))
            continue
        if not isinstance(parsed, (StdioMCPServer, RemoteMCPServer)):
            logger.error("跳过 MCP Server {}：不支持的 Server 类型", name)
            continue
        if scope == "run":
            allowed = (
                frozenset({"args", "env", "cwd"})
                if isinstance(parsed, StdioMCPServer)
                else frozenset({"url", "headers"})
            )
            try:
                _reject_unsupported_workspace(expanded, allowed)
            except ValueError as exc:
                logger.error("跳过 MCP Server {}：{}", name, exc)
                continue
        timeout = parsed.timeout / 1000 if parsed.timeout else None
        specs.append(MCPServerSpec(name=name, scope=scope, server=parsed, timeout=timeout))
    return specs


def _allowed(allow: frozenset[str], ref: MCPToolRef) -> bool:
    """统一授权规则：'*' 全部、'server/*' 整台 server、'server/tool' 精确；其余拒绝。"""
    for rule in allow:
        if rule == "*" or rule == f"{ref.server}/*" or rule == ref.key:
            return True
    return False


def _may_discover(allow: frozenset[str], server: str) -> bool:
    """授权规则是否可能命中该 Server（用于连接建立之前的前置过滤，空集不建连）。"""
    return any(rule == "*" or rule == server or rule.startswith(server + "/") for rule in allow)


def _server_answered(exc: Exception) -> bool:
    """只有服务端明确的 JSON-RPC 错误才算“已应答”；SDK 本地超时/连接关闭码不算。"""
    return isinstance(exc, MCPError) and exc.code not in _LOCAL_ERROR_CODES


async def _close_connections(connections: Iterable["_ServerConnection"]) -> None:
    """并发关闭一组连接；单个连接清理失败只记录，不阻止其它连接关闭。"""
    items = list(connections)
    results = await asyncio.gather(*(connection.aclose() for connection in items), return_exceptions=True)
    for connection, result in zip(items, results):
        if isinstance(result, BaseException):
            logger.bind(mcp_server=connection.spec.name).warning(
                "MCP 连接关闭失败：{}", _error_detail(result),
            )


class MCPRuntime:
    """进程级 MCP 运行时：配置、名称表与 process 连接；不持有任何 Agent 状态。"""

    def __init__(self, specs: Iterable[MCPServerSpec]) -> None:
        self.specs = tuple(specs)
        self.names = _ToolNames()
        self._process: dict[str, _ServerConnection] = {
            spec.name: _ServerConnection(spec, None, self.names)
            for spec in self.specs if spec.scope == "process"
        }
        self._closed = False

    @property
    def enabled(self) -> bool:
        """是否存在通过校验的 MCP Server。"""
        return bool(self.specs)

    @classmethod
    def load(cls, path: Path | None = None) -> "MCPRuntime | None":
        """读取并校验 mcp.json；默认配置缺失或 server 列表为空返回 None，文件级错误抛 MCPConfigError。"""
        target = path or DEFAULT_MCP_CONFIG
        if not target.exists():
            if path is None:
                logger.info("MCP 未启用：配置文件不存在 path={}", target)
                return None
            raise MCPConfigError(f"MCP 配置文件不存在：{target}")
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise MCPConfigError(f"MCP 配置文件无法解析：{_error_detail(exc)}") from exc
        specs = _parse_servers(raw)
        if not specs:
            logger.info("MCP 未启用：没有可用的 Server 定义 path={}", target)
            return None
        logger.info("MCP 已加载定义 servers={}", [spec.name for spec in specs])
        return cls(specs)

    def connection_for(self, server: str) -> _ServerConnection | None:
        """取 process 作用域的连接对象（不存在则返回 None）。"""
        return self._process.get(server)

    def open_session(
        self,
        workspace: Path,
        *,
        sandbox_policy: SandboxPolicy | None = None,
    ) -> "MCPSession":
        """为一次 Run 构造会话（run 作用域连接对象 + 工作区 + 可选 OS 沙箱策略）；同步、不连接。"""
        if self._closed:
            raise MCPServerClosed("runtime")
        return MCPSession(self, workspace, sandbox_policy=sandbox_policy)

    async def aclose(self) -> None:
        """应用关闭：并发关闭全部 process 作用域连接；幂等，单个失败不影响其它连接。"""
        if self._closed:
            return
        self._closed = True
        await _close_connections(self._process.values())


class MCPSession:
    """一次 Run 拥有的 run 连接对象与工作区；不跨 Run 共享连接，不在初始化时连接。"""

    def __init__(
        self,
        runtime: MCPRuntime,
        workspace: Path,
        *,
        sandbox_policy: SandboxPolicy | None = None,
    ) -> None:
        self.runtime = runtime
        self._workspace = workspace
        self._sandbox_policy = sandbox_policy
        self._closed = False
        self._run: dict[str, _ServerConnection] = {
            spec.name: _ServerConnection(
                spec, workspace, runtime.names, sandbox_policy=sandbox_policy,
            )
            for spec in runtime.specs if spec.scope == "run"
        }

    def connection_for(self, server: str) -> _ServerConnection | None:
        """按 server 名取 run 或 process 作用域的连接对象。"""
        return self._run.get(server) or self.runtime.connection_for(server)

    def ref_for_key(self, key: str) -> MCPToolRef | None:
        """按 key 取进程级身份；是否仍在当前目录由代目录判断。"""
        return self.runtime.names.ref_for_key(key)

    def ref_for_call(self, call_name: str) -> MCPToolRef | None:
        """按模型可见名取身份；不触网。"""
        return self.runtime.names.ref_for_call(call_name)

    def ref_for(self, identifier: str) -> MCPToolRef | None:
        """同时接受 server/tool key 与 mcp__ 调用名，返回进程级身份。"""
        return self.ref_for_key(identifier) or self.ref_for_call(identifier)

    def _candidates(self, allow: frozenset[str]) -> list[_ServerConnection]:
        """只返回授权可能命中的 Server 的连接对象；空 allow 不返回任何对象。"""
        out: list[_ServerConnection] = []
        for spec in self.runtime.specs:
            if not _may_discover(allow, spec.name):
                continue
            connection = self.connection_for(spec.name)
            if connection is not None and not connection.closed:
                out.append(connection)
        return out

    async def catalog(self, allow: frozenset[str], *, refresh: bool = False) -> list[MCPToolInfo]:
        """逐 Server 收集当前目录：先按 allow 预筛；单 Server 失败只跳过自己并记录。"""
        if self._closed:
            return []
        out: list[MCPToolInfo] = []
        for connection in self._candidates(allow):
            try:
                generation = await connection.refresh() if refresh else await connection.ensure()
            except Exception as exc:
                logger.bind(mcp_server=connection.spec.name).warning(
                    "MCP 目录不可用：{}", _error_detail(exc),
                )
                continue
            out.extend(info for info in generation.entries.values() if _allowed(allow, info.ref))
        return out

    async def lookup(self, ref: MCPToolRef) -> MCPToolInfo | None:
        """按已解析的工具身份查询当前目录（必要时建立连接）；不存在/连接失败返回 None。"""
        if self._closed:
            return None
        connection = self.connection_for(ref.server)
        if connection is None or connection.closed:
            return None
        try:
            generation = await connection.ensure()
        except Exception as exc:
            logger.bind(mcp_server=ref.server).warning(
                "MCP Server 不可用：{}", _error_detail(exc),
            )
            return None
        return generation.entries.get(ref.key)

    async def visible(
        self,
        loaded: Iterable[str],
        allow: frozenset[str],
        max_loaded: int,
        max_schema_bytes: int,
    ) -> list[MCPToolInfo]:
        """按加载顺序给出唯一可见集合：Loaded ∩ 当前代目录 ∩ Allowed，再受数量和总字节上限约束。"""
        if self._closed:
            return []
        out: list[MCPToolInfo] = []
        used = 0
        for key in loaded:
            ref = self.ref_for_key(key)
            if ref is None or not _allowed(allow, ref):
                continue
            connection = self.connection_for(ref.server)
            if connection is None or connection.closed:
                continue
            try:
                generation = await connection.ensure()
            except Exception as exc:
                logger.bind(mcp_server=ref.server).warning(
                    "MCP Server 不可用：{}", _error_detail(exc),
                )
                continue
            info = generation.entries.get(key)
            if info is None:
                continue
            if len(out) >= max_loaded or used + info.size_bytes > max_schema_bytes:
                continue
            out.append(info)
            used += info.size_bytes
        return out

    async def invoke_tool(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
        *,
        allow: frozenset[str],
        loaded: Iterable[str],
    ) -> ToolMessage | Command:
        """动态 MCP 工具的完整调用出口：租约、错误分类、探测退役；结果保持框架标准内容块。"""
        call = request.tool_call
        ref = self.ref_for_call(call["name"])
        if ref is None:
            return await handler(request)
        connection = self.connection_for(ref.server)
        if connection is None:
            return await handler(request)
        if ref.key not in set(loaded) or not _allowed(allow, ref):
            return _error_tool_message(
                call, f"工具 {call['name']} 未加载或当前配置无权使用，请先搜索并加载。",
            )

        # 阶段 A：取得一次调用许可（必要时建连）。此阶段尚未发送 tools/call，失败可确定“未执行”。
        async with AsyncExitStack() as stack:
            try:
                generation = await stack.enter_async_context(connection.lease())
            except (asyncio.CancelledError, GraphBubbleUp):
                raise
            except Exception as exc:
                logger.bind(mcp_server=ref.server).warning(
                    "MCP Server 连接失败，工具未执行 tool={}：{}", ref.key, _error_detail(exc),
                )
                return _error_tool_message(
                    call,
                    f"MCP Server {ref.server} 未连接，{call['name']} 未执行（{_error_kind(exc)}）。请稍后重试。",
                )

            # 阶段 B：真正调用。异常分类不再与建连失败混在一起。
            info = generation.entries.get(ref.key)
            if info is None:
                return _error_tool_message(call, "该 MCP 工具已不在当前目录，请重新搜索。")
            try:
                result = await handler(request.override(tool=info.tool))
            except (asyncio.CancelledError, GraphBubbleUp):
                # 取消与控制流中断不代表连接损坏：不探测、不退役，只由 lease 归还计数。
                raise
            except Exception as exc:
                if _server_answered(exc):
                    logger.bind(mcp_server=ref.server).warning(
                        "MCP 工具返回服务端错误 tool={}：{}", ref.key, _error_detail(exc),
                    )
                    return _error_tool_message(
                        call,
                        f"MCP 工具 {call['name']} 执行失败（服务端错误 {_error_kind(exc)}）。请检查参数后重试。",
                    )
                logger.bind(mcp_server=ref.server).warning(
                    "MCP 工具执行异常，结果未知 tool={}：{}", ref.key, _error_detail(exc),
                )
                if not await connection.probe(generation):
                    connection.retire(generation)
                return _error_tool_message(
                    call,
                    f"MCP 工具 {call['name']} 调用结果未知：请求可能已经执行；重试前请先确认目标状态。",
                )
            return result

    async def aclose(self) -> None:
        """关闭本 Run 的 run 作用域连接；幂等，单个失败不影响其它连接。"""
        if self._closed:
            return
        self._closed = True
        await _close_connections(self._run.values())
