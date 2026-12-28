"""技能文件读取中间件：读取公共 Skills 的 SKILL.md 时返回完整内容，避免默认 100 行截断。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import ToolCallRequest
from langchain_core.messages import ToolMessage
from langgraph.types import Command

_SKILL_READ_LIMIT = 1000


class SkillReadMiddleware(AgentMiddleware):
    """将 read_file 读取 /skills/**/SKILL.md 的 limit 提升到足以覆盖完整技能文档。"""

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command[Any]]],
    ) -> ToolMessage | Command[Any]:
        """拦截技能文件读取并补足 limit，其余文件读取保持原参数。"""
        call = request.tool_call
        if call.get("name") == "read_file":
            args = dict(call.get("args") or {})
            raw_path = str(args.get("file_path") or "").strip()
            path = raw_path.lstrip("/")
            if path.startswith("skills/") and path.endswith("/SKILL.md"):
                limit = args.get("limit")
                if not isinstance(limit, int) or isinstance(limit, bool) or limit < _SKILL_READ_LIMIT:
                    args["limit"] = _SKILL_READ_LIMIT
                    request = request.override(tool_call={**call, "args": args})
        return await handler(request)
