"""工作区文件中间件：按角色装配 DeepAgents 原生工具。"""

from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Literal

from deepagents.backends import CompositeBackend
from deepagents.middleware.filesystem import FilesystemMiddleware
from langchain.agents.middleware.types import ToolCallRequest
from langchain_core.messages import ToolMessage
from langgraph.types import Command

from app.agent.backend import WORKSPACE_PERMISSIONS
from app.agent.tokens import replace_message


def _reference_read_images(result: ToolMessage | Command) -> ToolMessage | Command:
    """将原生读图结果转为原件引用，图状态、事件和摘要归档均不保留 Base64。"""
    if not isinstance(result, ToolMessage) or result.name != "read_file" or isinstance(result.content, str):
        return result
    content = []
    for block in result.content:
        if isinstance(block, dict) and block.get("type") == "image":
            stored = result.additional_kwargs["read_file_path"].lstrip("/")
            ref = {"stored": stored, "filename": Path(stored).name,
                   "kind": "image", "mime": block["mime_type"]}
            block = {"type": "image", "url": "/" + stored,
                     "mime_type": ref["mime"], "extras": ref}
        content.append(block)
    return replace_message(result, content=content) if content != result.content else result


class WorkspaceFilesystemMiddleware(FilesystemMiddleware):
    """统一文件权限及角色工具范围，文件操作由框架实现。"""

    def __init__(
        self,
        *,
        backend: CompositeBackend,
        role: Literal["tutor", "worker", "explorer"],
        max_execute_timeout: int,
        tool_token_limit_before_evict: int | None,
    ) -> None:
        """装配原生文件工具、归档功能和角色权限。"""
        super().__init__(
            backend=backend,
            permissions=WORKSPACE_PERMISSIONS,
            tools=["ls", "read_file", "glob", "grep"] if role == "explorer" else [
                "ls", "read_file", "glob", "grep",
                "write_file", "edit_file", "delete", "execute"
            ],
            max_execute_timeout=max_execute_timeout,
            tool_token_limit_before_evict=tool_token_limit_before_evict,
        )

    def wrap_tool_call(
        self, request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], ToolMessage | Command],
    ) -> ToolMessage | Command:
        """在官方工具归档前将图片改为原件路径，保留其它文件处理。"""
        def read_with_references(call: ToolCallRequest) -> ToolMessage | Command:
            """转换真实工具输出中的图片，不重复存储原件。"""
            return _reference_read_images(handler(call))

        return super().wrap_tool_call(request, read_with_references)

    async def awrap_tool_call(
        self, request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
    ) -> ToolMessage | Command:
        """在官方异步工具归档前将图片改为原件路径。"""
        async def read_with_references(call: ToolCallRequest) -> ToolMessage | Command:
            """异步转换真实工具输出中的图片。"""
            return _reference_read_images(await handler(call))

        return await super().awrap_tool_call(request, read_with_references)
