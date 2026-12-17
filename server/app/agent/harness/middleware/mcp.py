"""Agent 侧 MCP 能力：加载状态、按需注入、动态分发与执行期最终校验。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from typing import Annotated, Any, NotRequired

from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import (
    AgentState,
    ExtendedModelResponse,
    ModelRequest,
    ModelResponse,
    PrivateStateAttr,
    ToolCallRequest,
)
from langchain_core.messages import ToolMessage
from langgraph.errors import GraphBubbleUp
from loguru import logger
from mcp import MCPError

from app.agent.runtime.mcp import MCPSession, _allowed, _error_detail, _server_answered
from app.agent.tools.mcp import MCP_LOADED, build_mcp_tools


class MCPState(AgentState):
    """MCP 已加载集合：不进图输入/输出、不下发子智能体、每 Run 默认为空。"""

    mcp_loaded: NotRequired[Annotated[list[str], PrivateStateAttr]]


def _error_tool_message(call: dict[str, Any], content: str) -> ToolMessage:
    """构造带配对 tool_call_id 的 MCP 错误回执（模型据此修正或确认状态）。"""
    return ToolMessage(
        content=content,
        name=call["name"],
        tool_call_id=call.get("id"),
        status="error",
    )


def _error_kind(exc: BaseException) -> str:
    """给出可安全进入模型上下文的异常类型名；不含消息正文、URL 或凭据。"""
    if isinstance(exc, MCPError):
        return f"{type(exc).__name__}(code={exc.code})"
    return type(exc).__name__


class MCPToolsMiddleware(AgentMiddleware):
    """单个 Agent 的 MCP 状态通道、Schema 注入、动态分发与执行期最终权限校验。"""

    state_schema = MCPState

    def __init__(
        self,
        *,
        session: MCPSession,
        allow: frozenset[str],
        max_loaded: int,
        max_schema_bytes: int,
    ) -> None:
        """保存本 Run 的会话、角色授权与上下限；同时注册三个管理工具。"""
        self.session = session
        self.allow = allow
        self.max_loaded = max_loaded
        self.max_schema_bytes = max_schema_bytes
        self.tools = build_mcp_tools(session, allow, max_loaded, max_schema_bytes)

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse | ExtendedModelResponse]],
    ) -> ModelResponse | ExtendedModelResponse:
        """按当前 state 现算可见工具，把其当前代 Schema 追加进本次模型请求（无缓存）。"""

        loaded = request.state.get(MCP_LOADED) or []
        infos = await self.session.visible(loaded, self.allow, self.max_loaded, self.max_schema_bytes)
        taken = {
            item.get("name") if isinstance(item, dict) else getattr(item, "name", None)
            for item in request.tools
        }
        extra: list[Any] = []
        for info in infos:
            name = info.tool.name
            if name in taken:
                logger.bind(mcp_server=info.ref.server).warning(
                    "MCP 工具名与现有工具冲突，跳过注入：{}", name,
                )
                continue
            extra.append(info.tool)
            taken.add(name)
        if extra:
            return await handler(request.override(tools=[*request.tools, *extra]))
        return await handler(request)

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[Any]],
    ) -> Any:
        """未静态注册的 MCP 工具执行入口：现查目录、现验加载与权限、按代调用并分类异常。"""

        call = request.tool_call
        if request.tool is not None:
            return await handler(request)

        ref = self.session.ref_for_call(call["name"])
        if ref is None:
            return await handler(request)
        connection = self.session.connection_for(ref.server)
        if connection is None:
            return await handler(request)

        loaded = request.state.get(MCP_LOADED) or []
        if ref.key not in loaded or not _allowed(self.allow, ref):
            return _error_tool_message(
                call, f"工具 {call['name']} 未加载或当前角色无权使用，请先搜索并加载。",
            )

        # 阶段 A：取得一次调用许可（必要时建连）。此阶段尚未发送 tools/call，失败可确定“未执行”。
        async with AsyncExitStack() as stack:
            try:
                generation = await stack.enter_async_context(connection.lease())
            except Exception as exc:
                logger.bind(mcp_server=ref.server).warning(
                    "MCP Server 连接失败，工具未执行 tool={}：{}", ref.key, _error_detail(exc),
                )
                return _error_tool_message(
                    call,
                    f"MCP Server {ref.server} 未连接，{call['name']} 未执行（{_error_kind(exc)}）。请稍后重试。",
                )

            # 阶段 B：真正调用。这里的异常不会被阶段 A 的 except 捕获。
            info = generation.entries.get(ref.key)
            if info is None:
                return _error_tool_message(call, "该 MCP 工具已不在当前目录，请重新搜索。")
            try:
                return await handler(request.override(tool=info.tool))
            except (asyncio.CancelledError, GraphBubbleUp):
                # 取消与控制流中断不代表连接损坏：不探测、不退役，只由 lease 归还计数。
                raise
            except Exception as exc:
                if _server_answered(exc):
                    # 服务端已明确应答失败：结果确定，连接健康无需探测。
                    logger.bind(mcp_server=ref.server).warning(
                        "MCP 工具返回服务端错误 tool={}：{}", ref.key, _error_detail(exc),
                    )
                    return _error_tool_message(
                        call,
                        f"MCP 工具 {call['name']} 执行失败（服务端错误 {_error_kind(exc)}）。请检查参数后重试。",
                    )
                # 结果未知：始终保持未知。连接健康单独探测，只有探测失败才退役当前代。
                logger.bind(mcp_server=ref.server).warning(
                    "MCP 工具执行异常，结果未知 tool={}：{}", ref.key, _error_detail(exc),
                )
                if not await connection.probe(generation):
                    connection.retire(generation)
                return _error_tool_message(
                    call,
                    f"MCP 工具 {call['name']} 调用结果未知：请求可能已经执行；重试前请先确认目标状态。",
                )
