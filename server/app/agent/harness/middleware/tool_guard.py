"""分别保护并发文件修改和 Shell 命令，文件权限边界由 Backend 负责。"""

from __future__ import annotations

import asyncio
import re
import shlex
from collections.abc import Awaitable, Callable
from pathlib import Path

from deepagents.backends import CompositeBackend
from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import ToolCallRequest
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.types import Command

from app.agent.runtime.backend import resolve_target
from app.storage.workspace import path_lock

# 按命令词匹配，避免把 echo 的普通文本或文件名中的 sudo 等子串误判为提权。
_DANGEROUS_COMMAND = re.compile(
    r"(?:^|[;&|\n])\s*(?:sudo|mkfs(?:\.\w+)?|shutdown|reboot|dd)(?=\s|$)",
    re.IGNORECASE,
)
_ROOT_DELETE = re.compile(
    r"""(?:^|[;&|\n])\s*rm\s+(-[^\s]+\s+)*(?:/\*?|~|\"/\"|'/')(?=\s|[;&|]|$)"""
)
_ROOT_SEARCH = re.compile(
    r"""(?:^|[;&|\n])\s*find\s+(?:-[HLP]+\s+)*(?:/|\"/\"|'/')(?=\s|[;&|]|$)"""
)
_SHELL_TOKEN = re.compile(
    r'''\#[^\n]*|(?P<operator>[;&|<>]+)|(?:[^\s;&|<>'"\\]|\\.|'[^']*'|"(?:\\.|[^"\\])*")+'''
)


def check_command(command: str) -> str | None:
    """检查明显的高危命令，返回拒绝原因；普通命令返回 None。

    Args:
        command: 实际传入 execute 的 Bash 命令。

    Returns:
        拒绝原因，或 None 表示通过轻量预检。
    """
    if _ROOT_SEARCH.search(command):
        return "操作被拒绝：禁止搜索宿主机根目录，请使用 find . 或文件检索工具定位工作区文件"
    if (
        _DANGEROUS_COMMAND.search(command)
        or _ROOT_DELETE.search(command)
        or ":(){" in command.replace(" ", "")
    ):
        return "操作被拒绝：拒绝执行破坏系统或提升权限的命令"
    # 保留引号与转义，不能将 echo 的正文或 /dev/null 后的分隔符当成设备写入。
    redirect = False
    for token in _SHELL_TOKEN.finditer(command):
        value = token.group()
        if value.startswith("#"):
            continue
        if token.group("operator") is not None:
            redirect = ">" in value
        else:
            if redirect:
                try:
                    tokens = shlex.split(value)
                except ValueError:
                    tokens = [value.strip("'\"")]
                target = tokens[0] if tokens else ""
                if target.startswith("/dev/") and target != "/dev/null":
                    return "操作被拒绝：拒绝直接写入设备文件"
            redirect = False
    return None


_FILE_MUTATIONS = {"write_file", "edit_file", "delete"}


class FileMutationMiddleware(AgentMiddleware):
    """拒绝同响应文件冲突，按文件串行提交。"""

    def __init__(self, *, backend: CompositeBackend) -> None:
        """基于共享路径锁串行提交同一物理文件的修改。"""
        self.backend = backend

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
    ) -> ToolMessage | Command:
        """拒绝同轮文件写入冲突，违规时返回配对的错误回执。

        Args:
            request: 当前工具调用及参数。
            handler: 框架文件处理及真实工具入口。

        Returns:
            原始工具结果或保留调用 ID 的错误 ToolMessage。
        """
        call = request.tool_call
        path = call["args"].get("file_path")
        if call["name"] not in _FILE_MUTATIONS or not isinstance(path, str):
            return await handler(request)
        try:
            resolved = resolve_target(path, self.backend)
        except (OSError, ValueError, RuntimeError):
            # 由文件工具产生标准的路径错误回执。
            return await handler(request)

        latest = next((msg for msg in reversed(request.state.get("messages", [])) if isinstance(msg, AIMessage)), None)
        if latest and any(
            other["id"] != call["id"] and other["name"] in _FILE_MUTATIONS
            and isinstance(other["args"].get("file_path"), str)
            and self._same_target(other["args"]["file_path"], resolved)
            for other in latest.tool_calls
        ):
            return ToolMessage(
                content="File modification failed: conflicting mutations to the same file in one response. Read the file to confirm progress, then issue one modification per response.",
                tool_call_id=call["id"], name=call["name"], status="error",
            )

        async with path_lock(resolved):
            # 原生文件操作在线程中执行，屏蔽嵌套取消直至提交结束再释放锁。
            cancelled = False
            task = asyncio.create_task(handler(request))
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    cancelled = True
            if cancelled:
                raise asyncio.CancelledError
            return task.result()

    def _same_target(self, path: str, target: Path) -> bool:
        """比较原生后端解析结果，非法参数留给工具自身返回错误。"""
        try:
            return resolve_target(path, self.backend) == target
        except (OSError, ValueError, RuntimeError):
            return False


class ShellGuardMiddleware(AgentMiddleware):
    """只预检 Shell 命令，不参与文件锁和写入策略。"""

    async def awrap_tool_call(
        self, request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
    ) -> ToolMessage | Command:
        """拒绝明确危险的命令，其余交给原生工具。"""
        call = request.tool_call
        command = call["args"].get("command")
        # 这里早于工具 Schema 校验；非字符串参数交给框架报告，不能当作命令解析。
        if call["name"] == "execute" and isinstance(command, str):
            reason = check_command(command)
            if reason is not None:
                return ToolMessage(
                    content=reason, tool_call_id=call["id"], name=call["name"], status="error"
                )
        return await handler(request)
