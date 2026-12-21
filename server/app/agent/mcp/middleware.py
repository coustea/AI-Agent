"""动态 MCP 工具中间件：按角色策略注入 Schema，并把动态调用交给会话出口。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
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
from langgraph.types import Command
from loguru import logger

from app.agent.mcp.runtime import MCPPolicy, MCPSession
from app.agent.mcp.tools import MCP_LOADED, build_mcp_tools


class MCPState(AgentState):
    """当前 Run 的 MCP 已加载集合；不进入图输入/输出，也不下发给子智能体。"""

    mcp_loaded: NotRequired[Annotated[list[str], PrivateStateAttr]]


class MCPToolsMiddleware(AgentMiddleware):
    """单个 Agent 的 MCP Schema 注入与动态分发入口。"""

    state_schema = MCPState

    def __init__(self, session: MCPSession, policy: MCPPolicy) -> None:
        self.session = session
        self.policy = policy
        self.tools = list(build_mcp_tools(session, policy))

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse | ExtendedModelResponse]],
    ) -> ModelResponse | ExtendedModelResponse:
        """按当前 loaded 集合现算可见工具并追加无冲突 Schema。"""
        loaded = request.state.get(MCP_LOADED) or []
        infos = await self.session.visible(
            loaded,
            self.policy.allow,
            self.policy.max_loaded,
            self.policy.max_schema_bytes,
        )
        taken = {
            item.get("name") if isinstance(item, dict) else getattr(item, "name", None)
            for item in request.tools
        }
        extra: list[Any] = []
        for info in infos:
            if info.tool.name in taken:
                logger.bind(mcp_server=info.ref.server).warning(
                    "MCP 工具名与现有工具冲突，跳过注入：{}", info.tool.name,
                )
                continue
            extra.append(info.tool)
            taken.add(info.tool.name)
        return await handler(request.override(tools=[*request.tools, *extra])) if extra else await handler(request)

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
    ) -> ToolMessage | Command:
        """静态工具直接放行；未注册的动态 MCP 名称交给会话执行完整调用状态机。"""
        if request.tool is not None:
            return await handler(request)
        loaded = request.state.get(MCP_LOADED) or []
        return await self.session.invoke_tool(
            request, handler, allow=self.policy.allow, loaded=loaded,
        )
