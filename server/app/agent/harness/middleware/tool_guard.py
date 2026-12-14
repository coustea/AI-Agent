"""分别保护并发文件修改和 Shell 命令，文件权限边界由 Backend 负责。"""

from __future__ import annotations

import os
import re
import shlex
from collections.abc import Awaitable, Callable
from pathlib import Path

from deepagents.backends import CompositeBackend
from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import ToolCallRequest
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.types import Command

from app.agent.runtime.backend import await_uninterruptible, resolve_target
from app.storage.workspace import path_lock

# 按命令词匹配，避免把 echo 的普通文本或文件名中的 sudo 等子串误判为提权。
_DANGEROUS_COMMAND = re.compile(
    r"(?:^|[;&|\n])\s*(?:sudo|mkfs(?:\.\w+)?|shutdown|reboot|dd)(?=\s|$)",
    re.IGNORECASE,
)
_ROOT_SEARCH = re.compile(
    r"""(?:^|[;&|\n])\s*find\s+(?:-[HLP]+\s+)*(?:/|\"/\"|'/')(?=\s|[;&|]|$)"""
)
_SHELL_TOKEN = re.compile(
    r'''\#[^\n]*|(?P<operator>[;&|<>\n]+)|(?:[^\s;&|<>\n'"\\]|\\.|'[^']*'|"(?:\\.|[^"\\])*")+'''
)
_ENV_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_WRAPPER_CMDS = frozenset({"command", "env", "nohup", "nice", "time"})
_GLOB_CHARS = frozenset({"*", "?", "["})


def _unquote(token: str) -> str:
    """剥离单个 Shell 词元的外层引号与转义。"""
    try:
        parts = shlex.split(token)
        return parts[0] if parts else ""
    except ValueError:
        return token.strip("'\"")


def _scan_command(command: str) -> tuple[list[list[str]], list[str], list[str]]:
    """单遍词法扫描命令，同时产出命令段列表、输出重定向目标与全部去引号词元。"""
    segments: list[list[str]] = []
    current: list[str] = []
    redirect_targets: list[str] = []
    all_tokens: list[str] = []
    pending_redirect: str | None = None

    for match in _SHELL_TOKEN.finditer(command):
        raw = match.group()
        if raw.startswith("#"):
            continue
        op = match.group("operator")
        if op is not None:
            # 遇到命令分隔符（; & | \n）时收束当前命令段；遇到重定向符时标记下一个词元为重定向目标。
            if any(ch in op for ch in (";", "&", "|", "\n")):
                if current:
                    segments.append(current)
                    current = []
                pending_redirect = None
            else:
                pending_redirect = op
            continue

        word = _unquote(raw)
        if word:
            all_tokens.append(word)
        if pending_redirect is not None:
            if ">" in pending_redirect and word:
                redirect_targets.append(word)
            pending_redirect = None
            continue
        if word:
            current.append(word)

    if current:
        segments.append(current)
    return segments, redirect_targets, all_tokens


def _resolve_candidate(raw: str, workspace_dir: Path | None) -> Path | None:
    """将命令参数中的路径词元解析为规范绝对路径，对含通配符路径回退到静态父目录。"""
    cleaned = raw.strip()
    if not cleaned:
        return None
    if cleaned.startswith("~"):
        cleaned = os.path.expanduser(cleaned)
    if any(ch in cleaned for ch in _GLOB_CHARS):
        # 含通配符时回退至首个通配符前的静态父目录，用于判定删除范围是否越出工作区。
        parts = Path(cleaned).parts
        static_parts: list[str] = []
        for part in parts:
            if any(ch in part for ch in _GLOB_CHARS):
                break
            static_parts.append(part)
        if not static_parts:
            return workspace_dir if workspace_dir is not None else None
        cleaned = str(Path(*static_parts))
    candidate = Path(cleaned)
    if not candidate.is_absolute():
        if workspace_dir is None:
            return None
        candidate = workspace_dir / candidate
    try:
        return candidate.resolve()
    except (OSError, RuntimeError, ValueError):
        return None


def _check_rm_segment(words: list[str], ws_root: Path | None) -> str | None:
    """校验 rm 命令的每个删除目标：工作区内（不含根目录与只读附件）放行，工作区外拦截。"""
    # 跳过前置环境变量赋值与 env/nohup/time 等包装命令，定位真实执行命令名。
    index = 0
    while index < len(words) and (_ENV_ASSIGN.match(words[index]) or words[index] in _WRAPPER_CMDS):
        index += 1
    if index >= len(words):
        return None
    cmd_name = words[index]
    if cmd_name != "rm" and not cmd_name.endswith("/rm"):
        return None

    # 提取 rm 的目标路径参数；遇到 -- 后即使参数以 - 开头也视为路径继续校验。
    operands: list[str] = []
    after_double_dash = False
    for value in words[index + 1 :]:
        if not after_double_dash and value == "--":
            after_double_dash = True
            continue
        if not after_double_dash and value.startswith("-") and value != "-":
            continue
        operands.append(value)
    if not operands:
        return None

    attachments_root = (ws_root / "attachments").resolve() if ws_root is not None else None
    for target in operands:
        if target in {"/", "/*", "~", "~/", "~/*"} or target.startswith(("$HOME", "${HOME}")):
            return "操作被拒绝：rm 仅允许删除当前会话工作区内的文件或目录"
        if ws_root is None:
            if target.startswith("/") or ".." in Path(target).parts:
                return "操作被拒绝：rm 仅允许删除当前会话工作区内的文件或目录"
            continue
        # 若通配符紧贴工作区根（如 *.tmp），允许清理匹配文件，但不允许删除工作区根目录本身。
        has_glob = any(ch in target for ch in _GLOB_CHARS)
        resolved = _resolve_candidate(target, ws_root)
        if resolved is None or not resolved.is_relative_to(ws_root):
            return "操作被拒绝：rm 仅允许删除当前会话工作区内的文件或目录"
        if resolved == ws_root and not has_glob:
            return "操作被拒绝：禁止删除当前会话工作区根目录"
        if attachments_root is not None and resolved.is_relative_to(attachments_root):
            return "操作被拒绝：禁止删除只读附件目录内容"
    return None


def _check_sensitive_paths(
    tokens: list[str],
    *,
    ws_root: Path | None,
    protected_files: tuple[Path, ...],
    isolated_roots: tuple[tuple[Path, str], ...],
) -> str | None:
    """拦截命令中显式访问后端凭据配置文件或跨用户隔离目录的路径词元。"""
    if not protected_files and not isolated_roots:
        return None

    for raw in tokens:
        # 先提取 --file=/path/config.yaml 或 CFG=/path/config.yaml 的等号右值，再跳过纯选项参数。
        token = raw.partition("=")[2] if ("=" in raw and not raw.startswith("/")) else raw
        if not token or token.startswith("-"):
            continue
        # 仅对形如路径或配置文件名的词元做解析，避免误伤普通代码片段与表达式。
        if "/" not in token and not token.startswith(("~", ".")) and not token.endswith((".yaml", ".yml", ".json")):
            continue
        resolved = _resolve_candidate(token, ws_root)
        if resolved is None:
            continue
        if resolved in protected_files:
            return "操作被拒绝：禁止读取或修改服务端凭据配置文件"
        for root, allowed_user in isolated_roots:
            if resolved == root:
                return "操作被拒绝：禁止跨用户枚举隔离数据根目录"
            if resolved.is_relative_to(root):
                rel = resolved.relative_to(root)
                if rel.parts and rel.parts[0] != allowed_user:
                    return "操作被拒绝：禁止访问其他用户的隔离目录"
    return None


def check_command(
    command: str,
    *,
    workspace_dir: Path | None = None,
    protected_files: tuple[Path, ...] = (),
    isolated_roots: tuple[tuple[Path, str], ...] = (),
    _pre_resolved: bool = False,
) -> str | None:
    """按黑名单检查明确高危命令、工作区外 rm 与敏感路径，其余指令一律放行。"""
    if _ROOT_SEARCH.search(command):
        return "操作被拒绝：禁止搜索宿主机根目录，请使用 find . 或文件检索工具定位工作区文件"
    if _DANGEROUS_COMMAND.search(command) or ":(){" in command.replace(" ", ""):
        return "操作被拒绝：拒绝执行破坏系统或提升权限的命令"

    segments, redirect_targets, all_tokens = _scan_command(command)

    # 拦截直接重定向写入块设备或系统设备文件（放行 /dev/null）。
    for target in redirect_targets:
        if target.startswith("/dev/") and target != "/dev/null":
            return "操作被拒绝：拒绝直接写入设备文件"

    ws_root = workspace_dir if _pre_resolved or workspace_dir is None else workspace_dir.resolve()
    for segment in segments:
        if (rm_reason := _check_rm_segment(segment, ws_root)) is not None:
            return rm_reason

    return _check_sensitive_paths(
        all_tokens,
        ws_root=ws_root,
        protected_files=protected_files if _pre_resolved else tuple(p.resolve() for p in protected_files),
        isolated_roots=isolated_roots if _pre_resolved else tuple((r.resolve(), u) for r, u in isolated_roots),
    )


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
        """拒绝同轮文件写入冲突，违规时返回配对的错误回执。"""
        call = request.tool_call
        path = call["args"].get("file_path")
        if call["name"] not in _FILE_MUTATIONS or not isinstance(path, str):
            return await handler(request)
        try:
            resolved = resolve_target(path, self.backend)
        except (OSError, ValueError, RuntimeError):
            return await handler(request)

        latest = next(
            (msg for msg in reversed(request.state.get("messages", [])) if isinstance(msg, AIMessage)),
            None,
        )
        if latest and any(
            other["id"] != call["id"]
            and other["name"] in _FILE_MUTATIONS
            and isinstance(other["args"].get("file_path"), str)
            and self._same_target(other["args"]["file_path"], resolved)
            for other in latest.tool_calls
        ):
            return ToolMessage(
                content=(
                    "File modification failed: conflicting mutations to the same file in one response. "
                    "Read the file to confirm progress, then issue one modification per response."
                ),
                tool_call_id=call["id"],
                name=call["name"],
                status="error",
            )

        async with path_lock(resolved):
            return await await_uninterruptible(handler(request))

    def _same_target(self, path: str, target: Path) -> bool:
        """比较原生后端解析结果，非法参数留给工具自身返回错误。"""
        try:
            return resolve_target(path, self.backend) == target
        except (OSError, ValueError, RuntimeError):
            return False


class ShellGuardMiddleware(AgentMiddleware):
    """仅预检明确高危命令、工作区外 rm 与敏感路径，其余指令全部放行。"""

    def __init__(
        self,
        *,
        workspace_dir: Path | None = None,
        protected_files: tuple[Path, ...] = (),
        isolated_roots: tuple[tuple[Path, str], ...] = (),
    ) -> None:
        """在装配阶段预解析当前会话工作区与受保护边界，避免每次执行重复系统调用。"""
        self.workspace_dir = workspace_dir.resolve() if workspace_dir is not None else None
        self.protected_files = tuple(path.resolve() for path in protected_files)
        self.isolated_roots = tuple((root.resolve(), user_id) for root, user_id in isolated_roots)

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
    ) -> ToolMessage | Command:
        """拒绝明确禁止的高危命令与越界删除，其余交给原生工具自由执行。"""
        call = request.tool_call
        command = call["args"].get("command")
        if call["name"] == "execute" and isinstance(command, str):
            reason = check_command(
                command,
                workspace_dir=self.workspace_dir,
                protected_files=self.protected_files,
                isolated_roots=self.isolated_roots,
                _pre_resolved=True,
            )
            if reason is not None:
                return ToolMessage(
                    content=reason,
                    tool_call_id=call["id"],
                    name=call["name"],
                    status="error",
                )
        return await handler(request)
