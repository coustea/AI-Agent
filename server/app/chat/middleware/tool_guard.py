"""拒绝同轮文件修改冲突并轻量预检命令；文件权限边界由 Backend 负责。"""

from __future__ import annotations

import re
import shlex
from collections.abc import Awaitable, Callable
from pathlib import Path

from langchain.agents.middleware import wrap_tool_call
from langchain.agents.middleware.types import ToolCallRequest
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.types import Command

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
                target = shlex.split(value)[0]
                if target.startswith("/dev/") and target != "/dev/null":
                    return "操作被拒绝：拒绝直接写入设备文件"
            redirect = False
    return None


def resolve_target(path: str, request: ToolCallRequest) -> Path | str:
    """把文件工具参数解析成物理路径，相对路径以会话工作区为起点。

    Args:
        path: 工具收到的 file_path 参数。
        request: 当前工具请求，用于读取会话工作区。

    Returns:
        解析后的物理路径；无法解析时返回原始参数，仅用于精确字符串比较。
    """
    workspace = getattr(getattr(request.runtime, "context", None), "workspace_dir", None)
    try:
        if Path(path).is_absolute():
            return Path(path).resolve()
        return (Path(workspace) / path).resolve() if workspace is not None else path
    except OSError:
        # 解析失败（权限、损坏链接）不能当成同一文件，保留原值继续比较。
        return path


@wrap_tool_call
async def guard_tool_call(
    request: ToolCallRequest,
    handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
) -> ToolMessage | Command:
    """拒绝同轮文件写入冲突及高危命令，违规时返回配对的错误回执。

    Args:
        request: 当前工具调用及参数。
        handler: 框架文件处理及真实工具入口。

    Returns:
        原始工具结果或保留调用 ID 的错误 ToolMessage。
    """
    call = request.tool_call
    if call["name"] in {"write_file", "append_file", "edit_file", "delete"}:
        latest = next(
            (msg for msg in reversed(request.state.get("messages", [])) if isinstance(msg, AIMessage)),
            None,
        )
        calls = latest.tool_calls if latest is not None else []
        path = call["args"].get("file_path")
        if isinstance(path, str):
            # 相对路径与绝对路径统一解析到会话工作区，同一物理文件视为同一目标。
            resolved = resolve_target(path, request)
            mutations = [
                item for item in calls
                if item["name"] in {"write_file", "append_file", "edit_file", "delete"}
                and isinstance(item["args"].get("file_path"), str)
                and resolve_target(item["args"]["file_path"], request) == resolved
            ]
            if len(mutations) > 1:
                return ToolMessage(
                    content="File modification failed: conflicting mutations to the same file in one response. Read the file to confirm progress, then issue one modification per response.",
                    tool_call_id=call["id"], name=call["name"], status="error",
                )
    command = call["args"].get("command")
    # 这里早于工具 Schema 校验；非字符串参数交给框架报告，不能当作命令解析。
    if call["name"] == "execute" and isinstance(command, str):
        reason = check_command(command)
        if reason is not None:
            return ToolMessage(
                content=reason, tool_call_id=call["id"], name=call["name"], status="error"
            )
    return await handler(request)
