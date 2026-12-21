"""为单次工具调用绑定当前角色与受信运行上下文，不承担观测或计量职责。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import ToolCallRequest
from langchain_core.messages import ToolMessage
from langgraph.types import Command

from app.agent.execution.contracts import AgentRunContext, tool_scope


class ToolScopeMiddleware(AgentMiddleware):
    """在工具执行期间设置当前角色与运行上下文的 ContextVar 作用域。"""

    def __init__(self, role: str, run_ctx: AgentRunContext) -> None:
        self.role = role
        self.run_ctx = run_ctx

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
    ) -> ToolMessage | Command:
        with tool_scope(self.role, self.run_ctx):
            return await handler(request)
