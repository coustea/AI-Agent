"""工作区文件中间件：按角色装配 DeepAgents 原生工具。"""

from typing import Literal

from deepagents.backends import CompositeBackend
from deepagents.middleware.filesystem import FilesystemMiddleware

from app.chat.workspace import WORKSPACE_PERMISSIONS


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
            offload_binary_content=True,
            tools=["ls", "read_file", "glob", "grep"] if role == "explorer" else [
                "ls", "read_file", "glob", "grep",
                "write_file", "edit_file", "delete", "execute"
            ],
            max_execute_timeout=max_execute_timeout,
            tool_token_limit_before_evict=tool_token_limit_before_evict,
        )
