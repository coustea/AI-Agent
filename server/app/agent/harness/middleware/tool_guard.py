"""Shell 最小护栏：拦截显式越界路径与少量宿主机高危操作，默认放行工作区内正常命令。"""

from __future__ import annotations

import os
import re
import shlex
from collections.abc import Awaitable, Callable
from pathlib import Path

from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import ToolCallRequest
from langchain_core.messages import ToolMessage
from langgraph.types import Command

# 轻量词法扫描：识别注释、操作符与带引号的词元，不执行也不展开变量。
_SHELL_TOKEN = re.compile(
    r'''\#[^\n]*|(?P<operator>[;&|<>\n]+)|(?:[^\s;&|<>\n'"\\]|\\.|'[^']*'|"(?:\\.|[^"\\])*")+'''
)
_ENV_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
# 少量明确涉及宿主机安全的高危命令，按命令基名匹配。
_DANGEROUS_COMMANDS = frozenset({
    "sudo", "su", "doas", "pkexec",
    "shutdown", "reboot", "poweroff", "halt",
    "fdisk", "sfdisk", "parted", "wipefs",
    "mount", "umount",
    "insmod", "rmmod", "modprobe",
    "iptables", "ip6tables", "nft", "ufw", "firewall-cmd",
    "systemctl", "systemd-run", "service",
})
# 宿主机系统目录：允许公共读取，禁止通过明确写操作修改。
_SYSTEM_WRITE_ROOTS = (
    "/etc", "/usr", "/bin", "/sbin", "/lib", "/lib64", "/boot", "/proc", "/sys", "/root", "/var",
    "/System", "/Library", "/Applications",
)
# 设备文件高危路径前缀：仅拦截明显针对磁盘/块设备的访问。
_DEVICE_PREFIXES = ("/dev/sd", "/dev/hd", "/dev/vd", "/dev/xvd", "/dev/nvme", "/dev/mmcblk", "/dev/disk")
_GLOB_CHARS = frozenset({"*", "?", "["})
# 常见命令包装器：跳过包装层定位真实命令名，避免绕过高危命令识别。
_WRAPPER_CMDS = frozenset({"command", "env", "nohup", "nice", "time"})
_WRAPPER_VALUE_FLAGS: dict[str, frozenset[str]] = {
    "nice": frozenset({"-n", "--adjustment"}),
    "env": frozenset({"-u", "--unset", "-C", "--chdir", "-S", "--split-string"}),
    "time": frozenset({"-f", "--format", "-o", "--output"}),
}


def _unquote(token: str) -> str:
    """剥离单个 Shell 词元的外层引号与转义。"""
    try:
        parts = shlex.split(token)
        return parts[0] if parts else ""
    except ValueError:
        return token.strip("'\"")


def _scan_command(command: str) -> tuple[list[list[str]], list[str], list[str]]:
    """单遍词法扫描命令，产出命令段、输出重定向目标与全部去引号词元。"""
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


def _command_index(segment: list[str]) -> int | None:
    """跳过前置环境变量赋值与常见包装命令，返回真实命令词元下标。"""
    index = 0
    while index < len(segment):
        token = segment[index]
        if _ENV_ASSIGN.match(token):
            index += 1
            continue
        base = Path(token).name.lower()
        if base in _WRAPPER_CMDS:
            index += 1
            value_flags = _WRAPPER_VALUE_FLAGS.get(base, frozenset())
            while index < len(segment) and segment[index].startswith("-"):
                flag = segment[index]
                index += 1
                if flag == "--":
                    break
                if flag in value_flags and index < len(segment):
                    index += 1
            continue
        return index
    return None


def _command_name(words: list[str]) -> str | None:
    """返回跳过包装后的命令基名。"""
    index = _command_index(words)
    return Path(words[index]).name.lower() if index is not None else None


def _resolve_candidate(raw: str, workspace_dir: Path) -> Path | None:
    """把命令中明确的路径词元按工作目录解析为真实路径；通配符回退到静态父目录。"""
    cleaned = raw.strip()
    if not cleaned:
        return None
    if cleaned.startswith("~"):
        cleaned = os.path.expanduser(cleaned)
    if any(ch in cleaned for ch in _GLOB_CHARS):
        parts = Path(cleaned).parts
        static_parts: list[str] = []
        for part in parts:
            if any(ch in part for ch in _GLOB_CHARS):
                break
            static_parts.append(part)
        cleaned = str(Path(*static_parts)) if static_parts else "."
    candidate = Path(cleaned)
    if not candidate.is_absolute():
        candidate = workspace_dir / candidate
    try:
        return candidate.resolve()
    except (OSError, RuntimeError, ValueError):
        return None


def _looks_like_path(token: str) -> bool:
    """仅将形如路径的词元当路径处理，普通代码片段与参数不参与解析。"""
    return "/" in token or token.startswith(("~", "./", "../")) or token in {".", ".."}


def _is_device_path(value: str) -> bool:
    """判断是否明确指向宿主机磁盘/块设备文件。"""
    return value.startswith(_DEVICE_PREFIXES)


def check_command(
    command: str,
    *,
    workspace_dir: Path | None = None,
    protected_files: tuple[Path, ...] = (),
    isolated_roots: tuple[tuple[Path, str], ...] = (),
    readonly_roots: tuple[Path, ...] = (),
    server_root: Path | None = None,
) -> str | None:
    """检查显式高危命令、明确写目标与跨用户隔离路径，其余一律放行。"""
    ws = workspace_dir.resolve() if workspace_dir is not None else None
    protected = tuple(path.resolve() for path in protected_files)
    isolated = tuple((root.resolve(), user_id) for root, user_id in isolated_roots)
    readonly = [root.resolve() for root in readonly_roots]
    if ws is not None and (ws / "attachments").exists():
        readonly.append((ws / "attachments").resolve())
    server = server_root.resolve() if server_root is not None else None

    def write_blocked(resolved: Path, raw: Path | None = None) -> str | None:
        for root in _SYSTEM_WRITE_ROOTS:
            root_path = Path(root)
            if (
                resolved == root_path or resolved.is_relative_to(root_path)
                or (raw is not None and (raw == root_path or raw.is_relative_to(root_path)))
            ):
                return "操作被拒绝：禁止修改宿主机系统目录"
        if any(resolved == item or resolved.is_relative_to(item) for item in protected):
            return "操作被拒绝：禁止读取或修改服务端凭据配置文件"
        if any(resolved.is_relative_to(root) for root in readonly):
            return "操作被拒绝：只读资源（公共 Skills 与原始附件）禁止修改"
        if server is not None and resolved.is_relative_to(server) and (ws is None or not resolved.is_relative_to(ws)):
            return "操作被拒绝：禁止修改后端源码与全局配置"
        return None

    if ":(){" in command.replace(" ", ""):
        return "操作被拒绝：拒绝执行宿主机高危或提权操作"
    segments, redirect_targets, all_tokens = _scan_command(command)

    for target in redirect_targets:
        if target.startswith("/dev/") and target != "/dev/null":
            return "操作被拒绝：拒绝直接写入设备文件"
        if ws is not None and (resolved := _resolve_candidate(target, ws)) is not None:
            raw = Path(os.path.expanduser(target))
            raw = raw if raw.is_absolute() else ws / raw
            if (reason := write_blocked(resolved, Path(os.path.normpath(str(raw))))) is not None:
                return reason

    for segment in segments:
        name = _command_name(segment)
        if name is None:
            continue
        if name in _DANGEROUS_COMMANDS or name == "mkfs" or name.startswith("mkfs."):
            return "操作被拒绝：拒绝执行宿主机高危或提权操作"
        if name == "rm":
            command_index = _command_index(segment)
            index = command_index if command_index is not None else 0
            operands: list[str] = []
            after_double_dash = False
            for value in segment[index + 1:]:
                if not after_double_dash and value == "--":
                    after_double_dash = True
                    continue
                if not after_double_dash and value.startswith("-") and value != "-":
                    continue
                operands.append(value)
            for target in operands:
                if target in {"/", "/*", "~", "~/", "~/*"} or target.startswith(("$HOME", "${HOME}")):
                    return "操作被拒绝：rm 仅允许删除当前会话工作区内的文件或目录"
                if ws is None:
                    if target.startswith("/") or ".." in Path(target).parts:
                        return "操作被拒绝：rm 仅允许删除当前会话工作区内的文件或目录"
                    continue
                resolved = _resolve_candidate(target, ws)
                if resolved is None or not resolved.is_relative_to(ws):
                    return "操作被拒绝：rm 仅允许删除当前会话工作区内的文件或目录"
                if resolved == ws and not any(ch in target for ch in _GLOB_CHARS):
                    return "操作被拒绝：禁止删除当前会话工作区根目录"
                raw = Path(os.path.expanduser(target))
                raw = raw if raw.is_absolute() else ws / raw
                if (reason := write_blocked(resolved, Path(os.path.normpath(str(raw))))) is not None:
                    return reason

    for raw in all_tokens:
        token = raw.partition("=")[2] if ("=" in raw and not raw.startswith("/")) else raw
        if not token or token.startswith("-") or any(ch.isspace() for ch in token):
            continue
        if _is_device_path(token):
            return "操作被拒绝：拒绝访问宿主机磁盘设备文件"
        if not _looks_like_path(token) and not token.endswith((".yaml", ".yml", ".json")):
            continue
        if ws is None:
            continue
        resolved = _resolve_candidate(token, ws)
        if resolved is None:
            continue
        if resolved in protected:
            return "操作被拒绝：禁止读取或修改服务端凭据配置文件"
        for root, allowed_user in isolated:
            if resolved == root:
                return "操作被拒绝：禁止跨用户枚举隔离数据根目录"
            if resolved.is_relative_to(root):
                rel = resolved.relative_to(root)
                if rel.parts and rel.parts[0] != allowed_user:
                    return "操作被拒绝：禁止访问其他用户的隔离目录"
    return None


class ShellGuardMiddleware(AgentMiddleware):
    """仅预检明确越界路径与少量宿主机高危操作，工作区内命令默认放行。"""

    def __init__(
        self,
        *,
        workspace_dir: Path | None = None,
        protected_files: tuple[Path, ...] = (),
        isolated_roots: tuple[tuple[Path, str], ...] = (),
        readonly_roots: tuple[Path, ...] = (),
        server_root: Path | None = None,
    ) -> None:
        """保存会话工作区、只读资源与等保护边界，避免每条命令重复解析。"""
        self.workspace_dir = workspace_dir.resolve() if workspace_dir is not None else None
        self.protected_files = tuple(path.resolve() for path in protected_files)
        self.isolated_roots = tuple((root.resolve(), user_id) for root, user_id in isolated_roots)
        self.readonly_roots = tuple(path.resolve() for path in readonly_roots)
        self.server_root = server_root.resolve() if server_root is not None else None

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
    ) -> ToolMessage | Command:
        """仅预检 execute 命令，拒绝时返回配对错误回执，其余交由原生工具执行。"""
        call = request.tool_call
        if call["name"] != "execute":
            return await handler(request)
        command = call["args"].get("command")
        if not isinstance(command, str):
            return await handler(request)
        if reason := check_command(
            command,
            workspace_dir=self.workspace_dir,
            protected_files=self.protected_files,
            isolated_roots=self.isolated_roots,
            readonly_roots=self.readonly_roots,
            server_root=self.server_root,
        ):
            return ToolMessage(
                content=reason,
                tool_call_id=call["id"],
                name=call["name"],
                status="error",
            )
        return await handler(request)
