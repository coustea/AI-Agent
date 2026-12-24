"""Agent 文件与 Shell 沙箱边界、进程组生命周期及角色后端装配。

复用 app.storage.workspace 的共享路径保护原语，并提供
DeepAgents 后端装配与虚拟挂载解析。
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import re
import shlex
import shutil
import signal
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Literal

from deepagents.backends import CompositeBackend, FilesystemBackend, LocalShellBackend
from deepagents.backends.protocol import (
    DeleteResult,
    EditResult,
    ExecuteResponse,
    ReadResult,
    WriteResult,
)
from deepagents.backends.utils import validate_path

from app.agent.execution.contracts import ChatPrincipal
from app.core.cancellation import await_uninterruptible
from app.core.config import CONFIG_FILE, SERVER_DIR
from app.storage.workspace import (
    UnsafePathError,
    ensure_single_link,
    ensure_within,
    path_lock,
)

# Shell 只继承运行所需的基础环境变量；HOME 与临时目录统一指向会话工作区。
_BASE_ENV_KEYS = frozenset({"PATH", "TERM", "SHELL", "USER", "LOGNAME", "LANG", "FONTCONFIG_FILE"})
# 仅定位宿主已有 fontconfig 配置，解决部分环境中文渲染找不到配置的问题；不配置字体家族或样式映射。
_FONTCONFIG_CANDIDATES = (
    "/opt/homebrew/etc/fonts/fonts.conf",
    "/usr/local/etc/fonts/fonts.conf",
    "/etc/fonts/fonts.conf",
)
_DANGEROUS_COMMANDS = frozenset({
    "sudo", "su", "doas", "pkexec",
    "shutdown", "reboot", "poweroff", "halt",
    "fdisk", "sfdisk", "parted", "mount", "umount", "systemctl", "systemd-run", "service",
    "ufw", "iptables", "ip6tables", "nft", "firewall-cmd",
    "insmod", "rmmod", "modprobe",
})
_SYSTEM_ROOTS = (
    "/etc", "/usr", "/bin", "/sbin", "/lib", "/lib64", "/boot", "/proc", "/sys", "/root", "/var",
    "/System", "/Library", "/Applications",
)
# 文件工具只接受工作区虚拟路径；这些宿主机根前缀若被静默拼接会生成递归嵌套目录，必须在入口拒绝。
_HOST_FILE_PREFIXES = (
    *_SYSTEM_ROOTS,
    "/Users", "/home", "/private", "/tmp", "/opt", "/Volumes", "/dev",
)
_DEVICE_RE = re.compile(r"/dev/(?:sd|hd|vd|xvd|nvme|mmcblk|disk)[\w/]*")
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_MUTATING_COMMANDS = frozenset({
    "rm", "mv", "touch", "mkdir", "tee", "truncate", "ln", "chmod", "chown", "install", "dd",
})


def minimal_shell_env(
    workspace_dir: Path | None = None,
    source: dict[str, str] | None = None,
    *,
    skills_dir: Path | None = None,
) -> dict[str, str]:
    """仅提供 Shell 子进程所需最小环境，并补齐 Skills 契约。

    Args:
        workspace_dir: 当前授权会话工作区；提供时隔离 HOME/TMP 并设置 WORKSPACE。
        source: 待过滤环境来源，默认宿主环境。
        skills_dir: 公共 Skills 根目录；提供时注入 SKILLS_DIR。

    Returns:
        过滤后的最小环境字典，不包含业务密钥或无关宿主机变量。
    """
    env = os.environ if source is None else source
    cleaned = {
        key: value for key, value in env.items()
        if key in _BASE_ENV_KEYS or key.startswith("LC_")
    }
    # 强制禁止 Python 在只读 Skills 等目录写入自动字节码；解释器路径来自当前运行环境。
    cleaned["PYTHONDONTWRITEBYTECODE"] = "1"
    if sys.executable:
        cleaned["SERVER_PYTHON"] = sys.executable
    # 将项目 Python 环境置于 PATH 首位，使技能直接使用预装依赖和 Python 3.13 兼容脚本，无需逐会话建 venv。
    runtime_bin = str(Path(sys.prefix) / "bin")
    path_parts = [
        part for part in cleaned.get("PATH", "").split(os.pathsep)
        if part and part != runtime_bin
    ]
    cleaned["PATH"] = os.pathsep.join([runtime_bin, *path_parts])
    # 注入全局 Node 模块目录（从当前 node 可执行文件推导），使 docx/pptxgenjs 等预装技能包可直接 require。
    node_modules_dirs: list[str] = []
    if existing_node_path := env.get("NODE_PATH", "").strip():
        node_modules_dirs.extend(part for part in existing_node_path.split(os.pathsep) if part)
    if node_bin := shutil.which("node", path=cleaned["PATH"]):
        global_nm = Path(node_bin).resolve().parent.parent / "lib" / "node_modules"
        if global_nm.is_dir():
            nm_str = str(global_nm)
            if nm_str not in node_modules_dirs:
                node_modules_dirs.append(nm_str)
    if node_modules_dirs:
        cleaned["NODE_PATH"] = os.pathsep.join(node_modules_dirs)
    # 仅复用宿主已有配置路径，不做字体家族或样式重定向。
    if "FONTCONFIG_FILE" not in cleaned:
        for candidate in _FONTCONFIG_CANDIDATES:
            if Path(candidate).is_file():
                cleaned["FONTCONFIG_FILE"] = candidate
                break
    if skills_dir is not None:
        cleaned["SKILLS_DIR"] = str(skills_dir.resolve())
    if workspace_dir is not None:
        workspace = workspace_dir.resolve()
        cleaned["WORKSPACE"] = str(workspace)
        temp_dir = workspace / ".temp"
        temp_dir.mkdir(parents=True, exist_ok=True)
        # macOS Unix domain socket 上限 104 字节，会话工作区路径过长会导致 agent-browser 启动失败；
        # 仅将 socket 目录指向短哈希私有目录，HOME/TMPDIR 仍保持隔离在工作区内。
        ws_hash = hashlib.sha256(str(workspace).encode("utf-8")).hexdigest()[:12]
        socket_root = Path("/tmp") if Path("/tmp").is_dir() else Path(tempfile.gettempdir())
        socket_dir = socket_root / f"ml-{ws_hash}"
        socket_dir.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(socket_dir, 0o700)
        cleaned.update({
            "HOME": str(workspace),
            "TMPDIR": str(temp_dir),
            "TMP": str(temp_dir),
            "TEMP": str(temp_dir),
            "AGENT_BROWSER_SOCKET_DIR": str(socket_dir),
        })
    return cleaned


def workspace_mount_roots(
    *,
    skills_dir: Path,
    memory_dir: Path,
    role: str | None,
) -> dict[str, Path]:
    """返回角色虚拟路径前缀到真实目录的唯一挂载映射，供后端与工具共用。"""
    mounts = {"/skills/": skills_dir}
    if role == "tutor":
        # 只有 Tutor 可以访问长期记忆目录，子智能体不直接接触记忆文件。
        mounts["/memory/"] = memory_dir
    return mounts


def _reject_host_absolute_path(path: str, roots: tuple[Path, ...] = ()) -> None:
    """拒绝把宿主机绝对路径当作文件工具虚拟路径，防止被拼成工作区内嵌套目录。"""
    in_host_prefix = any(
        path == prefix or path.startswith(f"{prefix}/") for prefix in _HOST_FILE_PREFIXES
    )
    in_known_root = any(
        path == str(root) or path.startswith(f"{root}/") for root in roots
    )
    if in_host_prefix or in_known_root:
        raise UnsafePathError(
            "文件工具只接受工作区虚拟路径（如 /output/report.pdf、/.temp/script.py），"
            "禁止传入宿主机绝对路径"
        )


def resolve_workspace_path(
    virtual_path: str,
    *,
    workspace_dir: Path,
    skills_dir: Path,
    memory_dir: Path,
    role: str | None,
) -> Path:
    """无状态解析虚拟路径到角色授权目录，并拒绝宿主路径、穿越、symlink 逃逸与硬链接。"""
    normalized = validate_path(virtual_path)
    _reject_host_absolute_path(
        normalized,
        (workspace_dir.resolve(), skills_dir.resolve(), memory_dir.resolve()),
    )
    mounts = workspace_mount_roots(
        skills_dir=skills_dir,
        memory_dir=memory_dir,
        role=role,
    )
    for prefix, root in mounts.items():
        if normalized.startswith(prefix):
            candidate = root / normalized[len(prefix):]
            checked = ensure_within(candidate, (root,), follow=True)
            ensure_single_link(checked)
            return checked
    candidate = workspace_dir / normalized.lstrip("/")
    checked = ensure_within(candidate, (workspace_dir,), follow=True)
    ensure_single_link(checked)
    return checked


class _WorkspacePathMixin:
    """给公开 FilesystemBackend 方法加边界、只读根与物理路径串行锁。"""

    def _init_workspace_guard(
        self,
        root_dir: Path | str | None,
        *,
        allowed_roots: tuple[Path, ...] | None = None,
        readonly_roots: tuple[Path, ...] = (),
    ) -> None:
        """初始化真实根目录与访问策略；root_dir 缺省时使用后端 cwd。"""
        root = Path(root_dir).resolve() if root_dir is not None else Path(self.cwd).resolve()
        self._guard_root = root
        self._allowed_roots = tuple(
            Path(item).resolve() for item in (allowed_roots or (root,))
        )
        self._readonly_roots = tuple(Path(item).resolve() for item in readonly_roots)

    def _check_path(self, file_path: str, *, write: bool = False, delete: bool = False) -> Path:
        """解析虚拟路径并验证宿主路径拒绝、真实归属、单硬链接、只读根与根目录删除保护。"""
        normalized = validate_path(file_path)
        _reject_host_absolute_path(
            normalized,
            (self._guard_root, *self._allowed_roots, Path(self.cwd).resolve()),
        )
        candidate = (
            Path(self.cwd) / normalized.lstrip("/")
            if getattr(self, "virtual_mode", True)
            else Path(normalized)
        )
        try:
            if delete and candidate.is_symlink():
                checked = ensure_within(candidate, self._allowed_roots, follow=False)
            else:
                checked = ensure_within(candidate, self._allowed_roots, follow=True)
                if not delete:
                    ensure_single_link(checked)
        except UnsafePathError:
            raise
        except (OSError, RuntimeError, ValueError) as exc:
            raise UnsafePathError(str(exc)) from exc
        if write or delete:
            mutable = (
                checked.parent.resolve() / checked.name
                if checked.is_symlink()
                else checked
            )
            if any(mutable == root or mutable.is_relative_to(root) for root in self._readonly_roots):
                raise UnsafePathError("禁止修改只读目录")
            if delete and mutable == self._guard_root:
                raise UnsafePathError("禁止删除当前会话工作区根目录")
        return checked

    def _symlink_delete(
        self, file_path: str, *, result_type: type[DeleteResult],
    ) -> DeleteResult | None:
        """删除工作区内 symlink 时只 unlink 链接本身，不跟随外部目标。"""
        try:
            normalized = validate_path(file_path)
            _reject_host_absolute_path(
                normalized,
                (self._guard_root, *self._allowed_roots, Path(self.cwd).resolve()),
            )
            candidate = (
                Path(self.cwd) / normalized.lstrip("/")
                if getattr(self, "virtual_mode", True)
                else Path(normalized)
            )
            if not candidate.is_symlink():
                return None
            checked = ensure_within(candidate, self._allowed_roots, follow=False)
            mutable = checked.parent.resolve() / checked.name
            if any(mutable == root or mutable.is_relative_to(root) for root in self._readonly_roots):
                raise UnsafePathError("禁止修改只读目录")
            if mutable == self._guard_root:
                raise UnsafePathError("禁止删除当前会话工作区根目录")
            checked.unlink()
            return result_type(path=file_path)
        except (OSError, RuntimeError, ValueError, UnsafePathError) as exc:
            return result_type(error=f"Error deleting '{file_path}': {exc}")

    def read(self, file_path: str, offset: int = 0, limit: int = 2000) -> ReadResult:
        try:
            self._check_path(file_path)
        except (OSError, RuntimeError, ValueError) as exc:
            return ReadResult(error=f"Error reading file '{file_path}': {exc}")
        return super().read(file_path, offset=offset, limit=limit)

    async def aread(self, file_path: str, offset: int = 0, limit: int = 2000) -> ReadResult:
        try:
            self._check_path(file_path)
        except (OSError, RuntimeError, ValueError) as exc:
            return ReadResult(error=f"Error reading file '{file_path}': {exc}")
        return await super().aread(file_path, offset=offset, limit=limit)

    def write(self, file_path: str, content: str) -> WriteResult:
        try:
            self._check_path(file_path, write=True)
        except (OSError, RuntimeError, ValueError) as exc:
            return WriteResult(error=f"Error writing file '{file_path}': {exc}")
        return super().write(file_path, content)

    async def awrite(self, file_path: str, content: str) -> WriteResult:
        try:
            resolved = self._check_path(file_path, write=True)
        except (OSError, RuntimeError, ValueError) as exc:
            return WriteResult(error=f"Error writing file '{file_path}': {exc}")
        async with path_lock(resolved):
            return await await_uninterruptible(super().awrite(file_path, content))

    def edit(
        self,
        file_path: str,
        old_string: str,
        new_string: str,
        replace_all: bool = False,
    ) -> EditResult:
        try:
            self._check_path(file_path, write=True)
        except (OSError, RuntimeError, ValueError) as exc:
            return EditResult(error=f"Error editing file '{file_path}': {exc}")
        return super().edit(file_path, old_string, new_string, replace_all=replace_all)

    async def aedit(
        self,
        file_path: str,
        old_string: str,
        new_string: str,
        replace_all: bool = False,
    ) -> EditResult:
        try:
            resolved = self._check_path(file_path, write=True)
        except (OSError, RuntimeError, ValueError) as exc:
            return EditResult(error=f"Error editing file '{file_path}': {exc}")
        async with path_lock(resolved):
            return await await_uninterruptible(
                super().aedit(file_path, old_string, new_string, replace_all=replace_all)
            )

    def delete(self, file_path: str) -> DeleteResult:
        link = self._symlink_delete(file_path, result_type=DeleteResult)
        if link is not None:
            return link
        try:
            resolved = self._check_path(file_path, delete=True)
        except (OSError, RuntimeError, ValueError) as exc:
            return DeleteResult(error=f"Error deleting '{file_path}': {exc}")
        return super().delete(file_path)

    async def adelete(self, file_path: str) -> DeleteResult:
        link = self._symlink_delete(file_path, result_type=DeleteResult)
        if link is not None:
            return link
        try:
            resolved = self._check_path(file_path, delete=True)
        except (OSError, RuntimeError, ValueError) as exc:
            return DeleteResult(error=f"Error deleting '{file_path}': {exc}")
        async with path_lock(resolved):
            return await await_uninterruptible(super().adelete(file_path))


class WorkspaceFilesystemBackend(_WorkspacePathMixin, FilesystemBackend):
    """挂载在技能或记忆根上的工作区后端，所有公共文件方法都经过统一边界。"""

    def __init__(
        self,
        root_dir: str | Path | None = None,
        *,
        allowed_roots: tuple[Path, ...] | None = None,
        readonly_roots: tuple[Path, ...] = (),
        **kwargs: Any,
    ) -> None:
        super().__init__(root_dir=root_dir, **kwargs)
        self._init_workspace_guard(
            root_dir, allowed_roots=allowed_roots, readonly_roots=readonly_roots,
        )


_WRAPPER_COMMANDS = frozenset({"env", "command", "nohup", "nice", "time"})
_WRAPPER_VALUE_FLAGS = frozenset({
    "-u", "--unset", "-C", "--chdir", "-n", "--adjustment",
    "-f", "--format", "-o", "--output", "-S", "--split-string",
})


def _command_position(words: list[str]) -> tuple[int, str]:
    """跳过环境变量赋值与常见命令包装器，返回真实命令下标与基名。"""
    index = 0
    while index < len(words):
        word = words[index]
        base = Path(word).name.lower()
        if _ENV_ASSIGN_RE.match(word):
            index += 1
            continue
        if base in _WRAPPER_COMMANDS:
            index += 1
            while index < len(words):
                current = words[index]
                if _ENV_ASSIGN_RE.match(current):
                    index += 1
                    continue
                if current.startswith("-"):
                    flag = current
                    index += 1
                    if flag in _WRAPPER_VALUE_FLAGS and index < len(words):
                        index += 1
                    continue
                break
            continue
        return index, base
    return len(words), ""


def _shell_words(command: str) -> list[tuple[list[str], str, int]]:
    """按简单控制运算符切分段，返回每段词元、真实命令基名与下标。"""
    segments: list[tuple[list[str], str, int]] = []
    for raw in re.split(r"[;&|\n]+", command):
        try:
            words = shlex.split(raw, comments=False, posix=True)
        except ValueError:
            words = raw.split()
        if not words:
            continue
        index, name = _command_position(words)
        segments.append((words, name, index))
    return segments


def _resolve_shell_path(raw: str, workspace_dir: Path) -> Path | None:
    """把命令中的显式路径解析为真实位置，相对路径以工作区为基准。"""
    if "://" in raw:
        return None
    cleaned = raw.strip().strip("'\"")
    if not cleaned or cleaned.startswith("-"):
        return None
    if cleaned.startswith(("$HOME", "${HOME}")):
        return None
    try:
        expanded = os.path.expanduser(cleaned)
        candidate = Path(expanded)
        if not candidate.is_absolute():
            candidate = workspace_dir / candidate
        return candidate.resolve()
    except (OSError, RuntimeError, ValueError):
        return None


def _is_under(path: Path, root: Path) -> bool:
    return path == root or path.is_relative_to(root)


def check_shell_command(
    command: str,
    *,
    workspace_dir: Path,
    protected_files: tuple[Path, ...] = (),
    isolated_roots: tuple[tuple[Path, str], ...] = (),
    readonly_roots: tuple[Path, ...] = (),
    server_root: Path | None = None,
) -> str | None:
    """低开销防手滑预检：拦明显宿主机破坏与明确越界，工作区内命令默认放行。"""
    ws = workspace_dir.resolve()
    compact = command.replace(" ", "")
    if ":(){" in compact or re.search(r":\(\)\s*\{", command):
        return "操作被拒绝：拒绝执行宿主机高危或提权操作"
    if _DEVICE_RE.search(command):
        return "操作被拒绝：拒绝访问宿主机磁盘设备文件"
    segments = _shell_words(command)
    for words, name, command_index in segments:
        if name in _DANGEROUS_COMMANDS or name.startswith("mkfs."):
            return "操作被拒绝：拒绝执行宿主机高危或提权操作"
        if name == "rm":
            for target in words[command_index + 1:]:
                if target == "--" or target.startswith("-"):
                    continue
                if target in {"/", "/*", "~", "~/", "~/*"} or target.startswith(("$HOME", "${HOME}")):
                    return "操作被拒绝：rm 仅允许删除当前会话工作区内的文件或目录"
                if target.startswith("~"):
                    return "操作被拒绝：rm 仅允许删除当前会话工作区内的文件或目录"
                resolved = _resolve_shell_path(target, ws)
                if resolved is None or not resolved.is_relative_to(ws) or resolved == ws:
                    return "操作被拒绝：rm 仅允许删除当前会话工作区内的文件或目录"
        names = {Path(word).name.lower() for word in words}
        for word in words:
            candidate = word
            if "=" in word:
                tail = word.split("=", 1)[1]
                if tail.startswith(("/", "~", "./", "../")):
                    candidate = tail
            if candidate is word and word.startswith("-"):
                continue
            if "://" in candidate or not (
                "/" in candidate or candidate.startswith(("~", "./", "../")) or candidate in {".", ".."}
            ):
                continue
            resolved = _resolve_shell_path(candidate, ws)
            if resolved is None:
                continue
            if any(_is_under(resolved, path.resolve()) for path in protected_files):
                return "操作被拒绝：禁止访问服务端凭据配置文件"
            if (
                not resolved.is_relative_to(ws)
                and any(
                    resolved == root or resolved.is_relative_to(root)
                    for root in (Path(item).resolve() for item in _SYSTEM_ROOTS)
                )
            ):
                if names & (_MUTATING_COMMANDS | {"cp", "sed", "dd"}):
                    if "cp" in names:
                        operands = [w for w in words if not w.startswith("-")][1:]
                        if len(operands) < 2 or resolved != _resolve_shell_path(operands[-1], ws):
                            continue
                    return "操作被拒绝：禁止修改宿主机系统目录"
            for root, allowed_user in isolated_roots:
                real_root = root.resolve()
                if resolved == real_root:
                    return "操作被拒绝：禁止枚举其他用户隔离目录"
                if resolved.is_relative_to(real_root):
                    rel = resolved.relative_to(real_root)
                    if rel.parts and rel.parts[0] != allowed_user:
                        return "操作被拒绝：禁止访问其他用户的隔离目录"
            if server_root is not None:
                real_server = server_root.resolve()
                allowed_readonly = any(
                    resolved == root.resolve() or resolved.is_relative_to(root.resolve())
                    for root in readonly_roots
                )
                allowed_isolated = any(
                    resolved.is_relative_to(root.resolve())
                    and bool(resolved.relative_to(root.resolve()).parts)
                    and resolved.relative_to(root.resolve()).parts[0] == allowed_user
                    for root, allowed_user in isolated_roots
                )
                if (
                    resolved.is_relative_to(real_server)
                    and not resolved.is_relative_to(ws)
                    and not allowed_readonly
                    and not allowed_isolated
                ):
                    return "操作被拒绝：禁止访问后端源码与全局配置"
            if any(resolved.is_relative_to(root.resolve()) for root in readonly_roots):
                mutating = bool(names & (_MUTATING_COMMANDS | {"cp", "sed"}))
                if mutating:
                    if "cp" in names:
                        operands = [w for w in words if not w.startswith("-")][1:]
                        if len(operands) < 2 or resolved != _resolve_shell_path(operands[-1], ws):
                            continue
                    return "操作被拒绝：只读资源（公共 Skills）禁止修改"
    for raw in re.findall(r"(?:>>?|&>|>\|)\s*([^\s;&|]+)", command):
        if resolved := _resolve_shell_path(raw, ws):
            if any(resolved.is_relative_to(root.resolve()) for root in readonly_roots):
                return "操作被拒绝：只读资源（公共 Skills）禁止修改"
            if not resolved.is_relative_to(ws) and any(
                resolved == root or resolved.is_relative_to(root)
                for root in (Path(item).resolve() for item in _SYSTEM_ROOTS)
            ):
                return "操作被拒绝：禁止修改宿主机系统目录"
    return None


async def _read_bounded_stream(
    stream: asyncio.StreamReader | None,
    limit: int,
) -> tuple[bytes, bool]:
    """增量读取子进程管道，超过上限后仅排空不缓存在内存中，防止大输出导致 OOM。"""
    if stream is None:
        return b"", False
    chunks: list[bytes] = []
    buffered = 0
    truncated = False
    # 按块读取而不是 read() 一次性读空：超过上限后继续排空管道但不保留字节，
    # 既能让子进程正常退出，又不会因为超大输出占满内存。
    while chunk := await stream.read(16384):
        if buffered < limit:
            remaining = limit - buffered
            if len(chunk) > remaining:
                chunks.append(chunk[:remaining])
                buffered += remaining
                truncated = True
            else:
                chunks.append(chunk)
                buffered += len(chunk)
        else:
            truncated = True
    return b"".join(chunks), truncated


async def _drain_pipe(stream: asyncio.StreamReader | None) -> None:
    """排空子进程管道至 EOF，确认共享描述符的进程组后代已关闭输出。"""
    with contextlib.suppress(Exception):
        await _read_bounded_stream(stream, 0)


def _signal_process_group(pgid: int, sig: int) -> bool:
    """向当前运行独占的 POSIX 进程组发送信号；进程组不存在时返回 False。"""
    try:
        os.killpg(pgid, sig)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def _is_process_group_alive(proc: asyncio.subprocess.Process) -> bool:
    """判断前台主进程或其独占 POSIX 进程组内是否仍有存活进程。"""
    if proc.returncode is None:
        return True
    # POSIX 上主进程退出并回收后，继承同一 pgid 的后代仍可能继续存活。
    return _signal_process_group(proc.pid, 0)


async def _wait_group_exit(
    proc: asyncio.subprocess.Process,
    pgid: int,
    timeout: float,
) -> bool:
    """在截止时间内等待主进程回收、标准输出管道关闭且整个 POSIX 进程组完全退出。"""
    clamped = max(0.0, timeout)
    deadline = time.monotonic() + clamped
    try:
        # 同时等待主进程回收与 stdout/stderr 排空：只等 proc.wait() 可能在管道仍有数据时提前返回。
        await asyncio.wait_for(
            asyncio.gather(proc.wait(), _drain_pipe(proc.stdout), _drain_pipe(proc.stderr)),
            timeout=clamped,
        )
    except TimeoutError:
        return False
    # 主进程退出不代表后代退出，继续探测同 pgid 的进程直到全部消失或超时。
    while _signal_process_group(pgid, 0):
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(0.01)
    return proc.returncode is not None


async def terminate_process_group(
    proc: asyncio.subprocess.Process,
    *,
    grace_seconds: float = 0.25,
) -> None:
    """终止单个前台命令及其完整子进程组并等待回收，不扫描也不触碰其他会话进程。"""
    if not _is_process_group_alive(proc):
        return
    pgid = proc.pid
    # start_new_session=True 保证 pgid == proc.pid 归本命令独占，即使主进程已退出也继续清理同组后代。
    _signal_process_group(pgid, signal.SIGTERM)
    # 先给进程组一个短暂宽限期自行退出，超时后再升级为 SIGKILL。
    if await _wait_group_exit(proc, pgid, grace_seconds):
        return
    _signal_process_group(pgid, signal.SIGKILL)
    await _wait_group_exit(proc, pgid, 2.0)


class ProcessTracker:
    """维护单轮运行创建的活跃进程组集合，仅在整个进程组确认退出后才解除所有权。"""

    def __init__(self) -> None:
        """初始化当前运行独占的活跃进程表。"""
        self._active: set[asyncio.subprocess.Process] = set()

    def register(self, proc: asyncio.subprocess.Process) -> None:
        """登记当前运行启动的前台子进程组。"""
        self._active.add(proc)

    def unregister_if_gone(self, proc: asyncio.subprocess.Process) -> bool:
        """仅当主进程与同组后代全部退出后解除登记，避免残留后台后代逃逸清理。"""
        if _is_process_group_alive(proc):
            return False
        self._active.discard(proc)
        return True

    async def terminate_all(self) -> None:
        """终止本轮全部仍存活的进程组并等待回收，确保释放会话占用前不再写入工作区。"""
        procs = list(self._active)
        if not procs:
            return
        # 各进程组并行终止，再统一等待；收尾阶段屏蔽取消，确保不会留下后台进程继续写工作区。
        tasks = [asyncio.create_task(terminate_process_group(proc)) for proc in procs]
        try:
            await await_uninterruptible(asyncio.gather(*tasks, return_exceptions=True))
        finally:
            # 无论终止是否成功都清空登记，避免下一轮重复处理已回收的进程对象。
            for proc in procs:
                self._active.discard(proc)


class AsyncLocalShellBackend(_WorkspacePathMixin, LocalShellBackend):
    """基于原生异步子进程的本地 Shell 后端，取消、超时与关闭时终止整个前台进程组。"""

    def __init__(
        self,
        *,
        process_tracker: ProcessTracker | None = None,
        workspace_dir: Path | str | None = None,
        allowed_roots: tuple[Path, ...] | None = None,
        readonly_roots: tuple[Path, ...] = (),
        protected_files: tuple[Path, ...] = (),
        isolated_roots: tuple[tuple[Path, str], ...] = (),
        shell_readonly_roots: tuple[Path, ...] = (),
        server_root: Path | None = None,
        **kwargs: Any,
    ) -> None:
        """绑定本轮进程归属跟踪器并初始化工作区文件与 Shell 边界。"""
        super().__init__(**kwargs)
        self._init_workspace_guard(
            kwargs.get("root_dir") or workspace_dir,
            allowed_roots=allowed_roots,
            readonly_roots=readonly_roots,
        )
        self._workspace_dir = Path(workspace_dir or self.cwd).resolve()
        self._protected_files = tuple(Path(path).resolve() for path in protected_files)
        self._isolated_roots = tuple((Path(root).resolve(), user) for root, user in isolated_roots)
        self._shell_readonly_roots = tuple(Path(root).resolve() for root in shell_readonly_roots)
        self._server_root = Path(server_root).resolve() if server_root is not None else None
        self._process_tracker = process_tracker

    def _command_error(self, command: str) -> str | None:
        """运行工作区 Shell 预检；只拦截明显越界与宿主机高危形式。"""
        return check_shell_command(
            command,
            workspace_dir=self._workspace_dir,
            protected_files=self._protected_files,
            isolated_roots=self._isolated_roots,
            readonly_roots=self._shell_readonly_roots,
            server_root=self._server_root,
        )

    def execute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
        """同步执行前台命令前先经过与异步路径相同的最小预检。"""
        if isinstance(command, str) and command:
            if reason := self._command_error(command):
                return ExecuteResponse(output=reason, exit_code=1, truncated=False)
        return super().execute(command, timeout=timeout)

    async def aexecute(
        self,
        command: str,
        *,
        timeout: int | None = None,
    ) -> ExecuteResponse:
        """异步执行前台 Shell 命令；取消或超时时终止其进程组并等待完全回收。"""
        if not command or not isinstance(command, str):
            return ExecuteResponse(
                output="Error: Command must be a non-empty string.",
                exit_code=1,
                truncated=False,
            )
        if reason := self._command_error(command):
            return ExecuteResponse(output=reason, exit_code=1, truncated=False)

        effective_timeout = timeout if timeout is not None else self._default_timeout
        if effective_timeout <= 0:
            raise ValueError(f"timeout must be positive, got {effective_timeout}")

        proc: asyncio.subprocess.Process | None = None
        try:
            # 独立会话（新进程组）让后续信号只命中本命令及其后代，不波及其他会话。
            proc = await asyncio.create_subprocess_shell(
                command,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(self.cwd),
                env=self._env,
                start_new_session=True,
            )
            if self._process_tracker is not None:
                self._process_tracker.register(proc)
            try:
                (stdout_bytes, stdout_truncated), (stderr_bytes, stderr_truncated), _ = await asyncio.wait_for(
                    asyncio.gather(
                        # stdout/stderr 与 wait 并行消费，避免任一管道写满导致子进程阻塞。
                        _read_bounded_stream(proc.stdout, self._max_output_bytes),
                        _read_bounded_stream(proc.stderr, self._max_output_bytes),
                        proc.wait(),
                    ),
                    timeout=effective_timeout,
                )
            except TimeoutError:
                # 超时后终止整个进程组，而不是只 kill 主进程，防止子命令继续占用工作区。
                await await_uninterruptible(terminate_process_group(proc))
                msg = (
                    f"Error: Command timed out after {effective_timeout} seconds (custom timeout). "
                    "The command may be stuck or require more time."
                    if timeout is not None
                    else (
                        f"Error: Command timed out after {effective_timeout} seconds. "
                        "For long-running commands, re-run using the timeout parameter."
                    )
                )
                return ExecuteResponse(output=msg, exit_code=124, truncated=False)

            output_parts: list[str] = []
            if stdout_bytes:
                output_parts.append(stdout_bytes.decode("utf-8", errors="replace"))
            if stderr_bytes:
                # stderr 逐行加前缀，模型能区分正常输出与诊断信息。
                stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()
                if stderr_text:
                    output_parts.extend(f"[stderr] {line}" for line in stderr_text.split("\n"))

            output = "\n".join(output_parts) if output_parts else "<no output>"
            truncated = stdout_truncated or stderr_truncated
            # 字节上限按 UTF-8 计算；二次截断时忽略不完整字符，保证返回文本可解码。
            output_bytes = output.encode("utf-8")
            if len(output_bytes) > self._max_output_bytes:
                output = output_bytes[: self._max_output_bytes].decode("utf-8", errors="ignore")
                truncated = True
            if truncated:
                output += f"\n\n... Output truncated at {self._max_output_bytes} bytes."

            returncode = proc.returncode or 0
            if returncode != 0:
                output = f"{output.rstrip()}\n\nExit code: {returncode}"
            return ExecuteResponse(output=output, exit_code=returncode, truncated=truncated)
        except asyncio.CancelledError:
            # 取消路径同样先回收进程组，再继续抛出，避免调用方看到取消但命令仍在运行。
            if proc is not None:
                with contextlib.suppress(asyncio.CancelledError):
                    await await_uninterruptible(terminate_process_group(proc))
            raise
        except Exception as exc:
            # 启动失败、权限错误等普通异常转成工具回执，让模型可以换命令重试。
            if proc is not None:
                await await_uninterruptible(terminate_process_group(proc))
            return ExecuteResponse(
                output=f"Error executing command ({type(exc).__name__}): {exc}",
                exit_code=1,
                truncated=False,
            )
        finally:
            if proc is not None and self._process_tracker is not None:
                # 仅在进程组全部退出后才释放登记；若主进程已退出但后代仍存活，保留到本轮收尾统一回收。
                self._process_tracker.unregister_if_gone(proc)


def _isolated_user_roots(principal: ChatPrincipal) -> tuple[tuple[Path, str], ...]:
    """从结构化会话目录推导需防跨用户枚举的隔离根，非标准测试目录不加限制。"""
    roots: list[tuple[Path, str]] = []
    workspace = principal.workspace_dir.resolve()
    if workspace.parent.parent.name == "chat":
        roots.append((workspace.parent.parent, principal.user_id))
    memory = principal.memory_dir.resolve()
    if memory.name == principal.user_id:
        roots.append((memory.parent, principal.user_id))
    return tuple(roots)


def build_backend(
    principal: ChatPrincipal,
    *,
    skills_dir: Path,
    shell_timeout: int,
    role: Literal["tutor", "worker", "explorer"],
    process_tracker: ProcessTracker | None = None,
) -> CompositeBackend:
    """装配角色后端：统一工作区、只读技能挂载、Tutor 记忆挂载与受约束 Shell。"""
    workspace = principal.workspace_dir.resolve()
    for name in ("attachments", "output", ".temp"):
        (workspace / name).mkdir(parents=True, exist_ok=True)

    skills = Path(skills_dir).resolve()
    memory = principal.memory_dir.resolve()
    mounts = workspace_mount_roots(
        skills_dir=skills,
        memory_dir=memory,
        role=role,
    )
    routes = {
        prefix: WorkspaceFilesystemBackend(
            root_dir=root,
            allowed_roots=(root,),
            readonly_roots=(root,) if prefix in {"/skills/", "/memory/"} else (),
        )
        for prefix, root in mounts.items()
    }
    backend = AsyncLocalShellBackend(
        root_dir=workspace,
        timeout=shell_timeout,
        inherit_env=False,
        env=minimal_shell_env(workspace, skills_dir=skills),
        workspace_dir=workspace,
        allowed_roots=(workspace,),
        # Explorer 是只读研究角色：即使未来绕过工具过滤直接调用后端，也不能改写工作区。
        readonly_roots=(workspace,) if role == "explorer" else (),
        shell_readonly_roots=(skills, memory),
        process_tracker=process_tracker,
        protected_files=(CONFIG_FILE, SERVER_DIR / "config" / "mcp.json"),
        isolated_roots=_isolated_user_roots(principal),
        server_root=SERVER_DIR,
    )
    return CompositeBackend(default=backend, routes=routes)
