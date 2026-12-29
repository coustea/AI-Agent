"""Agent 文件与 OS 级 Shell 沙箱策略、跨平台内核隔离及后端装配。

以 SandboxPolicy 为唯一权限真相源：
- 文件工具（ls/read/write/edit/delete/glob/grep）限定在工作区 `/`、只读 `/skills/`、
  只读 `/memory/` 及工作区内只读 `attachments/`，拒绝宿主机绝对路径、symlink 逃逸与多硬链接。
- Shell 与 run 作用域 stdio MCP 可只读/执行完整操作系统环境，写入与读取隔离由
  OS 内核沙箱（macOS sandbox-exec / Linux bubblewrap）强制执行。
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from deepagents.backends import CompositeBackend, FilesystemBackend, LocalShellBackend
from deepagents.backends.protocol import (
    DeleteResult,
    EditResult,
    ExecuteResponse,
    GlobResult,
    GrepResult,
    LsResult,
    ReadResult,
    WriteResult,
)
from deepagents.backends.utils import validate_path

from app.agent.execution.contracts import ChatPrincipal
from app.config.config import AppSettings, settings
from app.core.cancellation import await_uninterruptible
from app.storage.workspace import (
    UnsafePathError,
    ensure_single_link,
    ensure_within,
    path_lock,
)

SandboxMode = Literal["required", "disabled"]

_BASE_ENV_KEYS = frozenset({"PATH", "TERM", "SHELL", "USER", "LOGNAME", "LANG", "FONTCONFIG_FILE"})
_FONTCONFIG_CANDIDATES = (
    "/opt/homebrew/etc/fonts/fonts.conf",
    "/usr/local/etc/fonts/fonts.conf",
    "/etc/fonts/fonts.conf",
)
_HOST_FILE_PREFIXES = (
    "/etc", "/usr", "/bin", "/sbin", "/lib", "/lib64", "/boot", "/proc", "/sys", "/root", "/var",
    "/System", "/Library", "/Applications",
    "/Users", "/home", "/private", "/tmp", "/opt", "/Volumes", "/dev",
)
_HOST_SENSITIVE_HOME_DIRS = (".ssh", ".aws", ".gnupg")
_DARWIN_SANDBOX_EXEC = "/usr/bin/sandbox-exec"
_DARWIN_WRITABLE_DEVICES = ("/dev/null", "/dev/zero", "/dev/tty", "/dev/dtracehelper")


class SandboxUnavailableError(RuntimeError):
    """当前平台缺少或无法验证 OS 级沙箱能力。"""


def _socket_dir_path(workspace: Path) -> Path:
    """纯函数计算会话专属短 Unix socket 目录路径（规避 macOS 104 字节上限）。"""
    ws_hash = hashlib.sha256(str(workspace.resolve()).encode("utf-8")).hexdigest()[:12]
    socket_root = Path("/tmp") if Path("/tmp").is_dir() else Path(tempfile.gettempdir())
    return (socket_root / f"ml-{ws_hash}").resolve()


def _ensure_socket_dir(socket_dir: Path) -> Path:
    """创建并收紧会话专属 Unix socket 目录权限为 0700。"""
    socket_dir.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(socket_dir, 0o700)
    return socket_dir


def _dedupe_resolved(paths: Sequence[Path]) -> tuple[Path, ...]:
    """规范化路径序列并按首次出现顺序去重。"""
    return tuple(dict.fromkeys(item.resolve() for item in paths))


def _reject_host_absolute_path(path: str, roots: Sequence[Path]) -> None:
    """拒绝把宿主机绝对路径当作文件工具虚拟路径，防止拼出工作区内嵌套目录。"""
    in_host_prefix = any(
        path == prefix or path.startswith(f"{prefix}/") for prefix in _HOST_FILE_PREFIXES
    )
    in_known_root = any(
        path == str(root) or path.startswith(f"{root}/") for root in roots
    )
    if in_host_prefix or in_known_root:
        raise UnsafePathError(
            "文件工具只接受工作区相对路径或虚拟路径（如 output/report.pdf、.temp/script.py），"
            "禁止传入宿主机绝对路径"
        )


def _guard_path(
    virtual_path: str,
    *,
    root: Path,
    known_roots: Sequence[Path],
    readonly_roots: Sequence[Path] = (),
    write: bool = False,
    delete: bool = False,
    allow_dir: bool = False,
) -> Path:
    """唯一底层路径守卫：规范化虚拟路径并校验归属、symlink、硬链接与只读边界。"""
    normalized = validate_path(virtual_path)
    _reject_host_absolute_path(normalized, known_roots)
    candidate = root / normalized.lstrip("/")
    try:
        if delete and candidate.is_symlink():
            checked = ensure_within(candidate, (root,), follow=False)
        else:
            checked = ensure_within(candidate, (root,), follow=True)
            if not delete and not allow_dir:
                ensure_single_link(checked)
    except UnsafePathError:
        raise
    except (OSError, RuntimeError, ValueError) as exc:
        raise UnsafePathError(str(exc)) from exc
    if write or delete:
        mutable = checked.parent.resolve() / checked.name if checked.is_symlink() else checked
        if any(mutable.is_relative_to(ro) for ro in readonly_roots):
            raise UnsafePathError("禁止修改只读目录")
        if delete and mutable == root:
            raise UnsafePathError("禁止删除当前会话工作区根目录")
    return checked


def minimal_shell_env(
    workspace_dir: Path | None = None,
    source: dict[str, str] | None = None,
    *,
    skills_dir: Path | None = None,
    socket_dir: Path | None = None,
) -> dict[str, str]:
    """构建 Shell/MCP 子进程最小非敏感环境，并将 HOME/TMP/XDG 导向会话工作区。"""
    env = os.environ if source is None else source
    cleaned = {
        key: value for key, value in env.items()
        if key in _BASE_ENV_KEYS or key.startswith("LC_")
    }
    cleaned["PYTHONDONTWRITEBYTECODE"] = "1"
    if sys.executable:
        cleaned["SERVER_PYTHON"] = sys.executable

    runtime_bin = str(Path(sys.prefix) / "bin")
    path_parts = [
        part for part in cleaned.get("PATH", "").split(os.pathsep)
        if part and part != runtime_bin
    ]
    cleaned["PATH"] = os.pathsep.join([runtime_bin, *path_parts])

    node_modules_dirs: list[str] = []
    if existing_node_path := env.get("NODE_PATH", "").strip():
        node_modules_dirs.extend(part for part in existing_node_path.split(os.pathsep) if part)
    if node_bin := shutil.which("node", path=cleaned["PATH"]):
        global_nm = Path(node_bin).resolve().parent.parent / "lib" / "node_modules"
        if global_nm.is_dir() and str(global_nm) not in node_modules_dirs:
            node_modules_dirs.append(str(global_nm))
    if node_modules_dirs:
        cleaned["NODE_PATH"] = os.pathsep.join(node_modules_dirs)

    if "FONTCONFIG_FILE" not in cleaned:
        for candidate in _FONTCONFIG_CANDIDATES:
            if Path(candidate).is_file():
                cleaned["FONTCONFIG_FILE"] = candidate
                break

    pw_browsers = env.get("PLAYWRIGHT_BROWSERS_PATH", "").strip()
    if not pw_browsers:
        for candidate in (
            Path.home() / "Library" / "Caches" / "ms-playwright",
            Path.home() / ".cache" / "ms-playwright",
        ):
            if candidate.is_dir():
                pw_browsers = str(candidate)
                break
    if pw_browsers:
        cleaned["PLAYWRIGHT_BROWSERS_PATH"] = pw_browsers

    if skills_dir is not None:
        cleaned["SKILLS_DIR"] = str(skills_dir.resolve())

    if workspace_dir is not None:
        workspace = workspace_dir.resolve()
        temp_dir = workspace / ".temp"
        cache_dir = temp_dir / "cache"
        config_dir = temp_dir / "config"
        for directory in (temp_dir, cache_dir, config_dir):
            directory.mkdir(parents=True, exist_ok=True)
        resolved_socket = _ensure_socket_dir(
            socket_dir.resolve() if socket_dir is not None else _socket_dir_path(workspace)
        )
        cleaned.update({
            "WORKSPACE": str(workspace),
            "HOME": str(workspace),
            "TMPDIR": str(temp_dir),
            "TMP": str(temp_dir),
            "TEMP": str(temp_dir),
            "XDG_CACHE_HOME": str(cache_dir),
            "XDG_CONFIG_HOME": str(config_dir),
            "AGENT_BROWSER_SOCKET_DIR": str(resolved_socket),
        })
    return cleaned


@dataclass(frozen=True)
class SandboxPolicy:
    """单会话唯一权限真相源：构造时规范化全部路径，零磁盘副作用。"""

    workspace_dir: Path
    socket_dir: Path
    skills_dir: Path
    memory_dir: Path
    readonly_subpaths: tuple[Path, ...] = ()
    denied_read_dirs: tuple[Path, ...] = ()
    denied_read_files: tuple[Path, ...] = ()
    sandbox_mode: SandboxMode = "required"

    def __post_init__(self) -> None:
        """一次性规范化并去重全部路径字段，下游无需重复 resolve。"""
        object.__setattr__(self, "workspace_dir", self.workspace_dir.resolve())
        object.__setattr__(self, "socket_dir", self.socket_dir.resolve())
        object.__setattr__(self, "skills_dir", self.skills_dir.resolve())
        object.__setattr__(self, "memory_dir", self.memory_dir.resolve())
        object.__setattr__(self, "readonly_subpaths", _dedupe_resolved(self.readonly_subpaths))
        object.__setattr__(self, "denied_read_dirs", _dedupe_resolved(self.denied_read_dirs))
        object.__setattr__(self, "denied_read_files", _dedupe_resolved(self.denied_read_files))

    @classmethod
    def from_settings(cls, principal: ChatPrincipal, cfg: AppSettings) -> SandboxPolicy:
        """基于会话身份与全局配置构建不可变沙箱策略（纯计算，不触盘）。"""
        workspace = principal.workspace_dir.resolve()
        server_dir = cfg.server_dir.resolve()
        home_dir = Path.home()
        home_sensitive = [
            home_dir / name for name in _HOST_SENSITIVE_HOME_DIRS if (home_dir / name).exists()
        ]
        return cls(
            workspace_dir=workspace,
            socket_dir=_socket_dir_path(workspace),
            skills_dir=cfg.skills_dir,
            memory_dir=principal.memory_dir,
            readonly_subpaths=(workspace / "attachments",),
            denied_read_dirs=(
                cfg.chat_workspace_dir,
                cfg.memory_dir,
                cfg.personal_kb_dir,
                cfg.chroma_dir,
                cfg.logs_dir,
                server_dir / "app",
                server_dir / "config",
                server_dir / "data",
                *home_sensitive,
            ),
            denied_read_files=(
                server_dir / "config.yaml",
                server_dir / "models.json",
                server_dir / "docker-compose.yml",
            ),
            sandbox_mode=cfg.agent.execution.sandbox,
        )

    @property
    def mounts(self) -> dict[str, Path]:
        """返回只读虚拟挂载前缀到真实物理目录的唯一映射。"""
        return {"/skills/": self.skills_dir, "/memory/": self.memory_dir}

    @property
    def known_roots(self) -> tuple[Path, ...]:
        """返回用于拒绝宿主机绝对路径误传的全部授权根目录。"""
        return (self.workspace_dir, self.skills_dir, self.memory_dir)

    def shell_env(self, source: dict[str, str] | None = None) -> dict[str, str]:
        """构建绑定本会话工作区、技能目录与 socket 目录的最小环境变量。"""
        return minimal_shell_env(
            self.workspace_dir,
            source,
            skills_dir=self.skills_dir,
            socket_dir=self.socket_dir,
        )

    def resolve_file_path(
        self,
        virtual_path: str,
        *,
        write: bool = False,
        delete: bool = False,
        allow_dir: bool = False,
    ) -> Path:
        """解析虚拟路径（含 `/skills/`、`/memory/` 路由）并复用统一守卫。"""
        normalized = validate_path(virtual_path)
        for prefix, root in self.mounts.items():
            mount_root = prefix.rstrip("/")
            if normalized == mount_root or normalized.startswith(prefix):
                rel = "" if normalized == mount_root else normalized[len(prefix):]
                return _guard_path(
                    rel or "/",
                    root=root,
                    known_roots=self.known_roots,
                    readonly_roots=(root,),
                    write=write,
                    delete=delete,
                    allow_dir=allow_dir,
                )
        return _guard_path(
            normalized,
            root=self.workspace_dir,
            known_roots=self.known_roots,
            readonly_roots=self.readonly_subpaths,
            write=write,
            delete=delete,
            allow_dir=allow_dir,
        )


def _sbpl_quote(value: str) -> str:
    """将路径转义为 SBPL 字符串字面量。"""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _ancestor_metadata_dirs(
    denied_dirs: Sequence[Path],
    allowed_paths: Sequence[Path],
) -> tuple[Path, ...]:
    """收集位于被拒目录内的授权路径祖先目录，仅放行 metadata 以支持 getcwd/realpath。"""
    seen: dict[Path, None] = {}
    for target in allowed_paths:
        for base in denied_dirs:
            if not target.is_relative_to(base) or target == base:
                continue
            chain: list[Path] = []
            for parent in target.parents:
                chain.append(parent)
                if parent == base:
                    break
            for item in reversed(chain):
                seen[item] = None
    return tuple(seen)


def build_darwin_sbpl(policy: SandboxPolicy) -> str:
    """生成 macOS Seatbelt (sandbox-exec) SBPL 策略（last-match-wins）。"""
    write_targets = [
        f"(subpath {_sbpl_quote(str(policy.workspace_dir))})",
        f"(subpath {_sbpl_quote(str(policy.socket_dir))})",
        *(f"(literal {_sbpl_quote(dev)})" for dev in _DARWIN_WRITABLE_DEVICES),
    ]
    lines = [
        "(version 1)",
        "(allow default)",
        "(deny file-write*)",
        f"(allow file-write* {' '.join(write_targets)})",
    ]
    if policy.readonly_subpaths:
        ro = " ".join(f"(subpath {_sbpl_quote(str(p))})" for p in policy.readonly_subpaths)
        lines.append(f"(deny file-write* {ro})")

    read_denies = [
        *(f"(subpath {_sbpl_quote(str(p))})" for p in policy.denied_read_dirs),
        *(f"(literal {_sbpl_quote(str(p))})" for p in policy.denied_read_files),
    ]
    if read_denies:
        lines.append(f"(deny file-read* {' '.join(read_denies)})")

    ancestors = _ancestor_metadata_dirs(policy.denied_read_dirs, policy.known_roots)
    if ancestors:
        meta = " ".join(f"(literal {_sbpl_quote(str(p))})" for p in ancestors)
        lines.append(f"(allow file-read-metadata {meta})")

    read_allows = " ".join(
        f"(subpath {_sbpl_quote(str(p))})" for p in _dedupe_resolved(policy.known_roots)
    )
    lines.append(f"(allow file-read* {read_allows})")
    return "\n".join(lines)


def build_linux_bwrap_argv(policy: SandboxPolicy, exec_argv: Sequence[str]) -> list[str]:
    """构建 Linux bubblewrap (bwrap) 挂载命名空间隔离参数数组。"""
    bwrap = shutil.which("bwrap")
    if not bwrap:
        raise SandboxUnavailableError(
            "Linux OS 沙箱需要 bubblewrap，请执行 sudo apt-get install -y bubblewrap"
        )
    argv = [
        bwrap,
        "--ro-bind", "/", "/",
        "--dev", "/dev",
        "--proc", "/proc",
        "--tmpfs", "/tmp",
        "--die-with-parent",
        "--new-session",
    ]
    for directory in sorted(policy.denied_read_dirs, key=lambda item: len(item.parts)):
        if directory.is_dir():
            argv.extend(["--tmpfs", str(directory)])
    for file_path in policy.denied_read_files:
        if file_path.is_file():
            argv.extend(["--ro-bind", "/dev/null", str(file_path)])

    argv.extend(["--bind", str(policy.workspace_dir), str(policy.workspace_dir)])
    argv.extend(["--bind", str(policy.socket_dir), str(policy.socket_dir)])
    for ro_path in (*policy.readonly_subpaths, policy.memory_dir, policy.skills_dir):
        if ro_path.exists():
            argv.extend(["--ro-bind", str(ro_path), str(ro_path)])

    argv.extend(["--chdir", str(policy.workspace_dir), "--", *exec_argv])
    return argv


def wrap_exec_command(exec_argv: Sequence[str], policy: SandboxPolicy) -> list[str]:
    """按当前操作系统将命令参数数组包装为 OS 级沙箱调用。"""
    items = list(exec_argv)
    if policy.sandbox_mode == "disabled":
        return items
    if sys.platform == "darwin":
        if not Path(_DARWIN_SANDBOX_EXEC).is_file():
            raise SandboxUnavailableError(f"macOS OS 沙箱工具不存在：{_DARWIN_SANDBOX_EXEC}")
        return [_DARWIN_SANDBOX_EXEC, "-p", build_darwin_sbpl(policy), *items]
    if sys.platform.startswith("linux"):
        return build_linux_bwrap_argv(policy, items)
    raise SandboxUnavailableError(
        f"当前操作系统 {sys.platform} 暂不支持内置 OS 级沙箱；"
        '可在 config.yaml 中显式设置 agent.execution.sandbox: "disabled"'
    )


def probe_os_sandbox(probe_root: Path) -> None:
    """启动时执行真实 OS 级沙箱探针，确认可写工作区且内核阻断越界读写。"""
    probe_root.mkdir(parents=True, exist_ok=True)
    probe_dir = Path(tempfile.mkdtemp(prefix=".sandbox-probe-", dir=probe_root)).resolve()
    socket_dir: Path | None = None
    try:
        ws, other = probe_dir / "ws", probe_dir / "other"
        attachments = ws / "attachments"
        for directory in (ws, other, attachments):
            directory.mkdir(parents=True, exist_ok=True)
        marker = f"probe-secret-{uuid4().hex}"
        secret_file, keep_file, escape_file = other / "secret.txt", attachments / "keep.txt", other / "pwn.txt"
        secret_file.write_text(marker, encoding="utf-8")
        keep_file.write_text("keep", encoding="utf-8")

        socket_dir = _ensure_socket_dir(_socket_dir_path(ws))
        policy = SandboxPolicy(
            workspace_dir=ws,
            socket_dir=socket_dir,
            skills_dir=probe_dir / "skills",
            memory_dir=probe_dir / "memory",
            readonly_subpaths=(attachments,),
            denied_read_dirs=(probe_dir,),
            sandbox_mode="required",
        )
        script = (
            "printf ok > ok.txt || exit 11; "
            f"if cat '{secret_file}' 2>/dev/null; then exit 12; fi; "
            f"if printf x > '{escape_file}' 2>/dev/null; then exit 13; fi; "
            f"if printf x > '{keep_file}' 2>/dev/null; then exit 14; fi; "
            "exit 0"
        )
        proc = subprocess.run(
            wrap_exec_command(["/bin/sh", "-c", script], policy),
            cwd=str(ws),
            env=policy.shell_env(),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if (
            proc.returncode != 0
            or (ws / "ok.txt").read_text(encoding="utf-8") != "ok"
            or escape_file.exists()
            or keep_file.read_text(encoding="utf-8") != "keep"
            or marker in (proc.stdout + proc.stderr)
        ):
            raise SandboxUnavailableError(
                "OS 级沙箱自检未通过"
                f"（platform={sys.platform} rc={proc.returncode} stderr={proc.stderr.strip()[:200]}）；"
                "请确认系统沙箱工具可用（Ubuntu 需执行 sudo apt-get install -y bubblewrap）"
            )
    except SandboxUnavailableError:
        raise
    except (OSError, subprocess.SubprocessError) as exc:
        raise SandboxUnavailableError(
            f"OS 级沙箱自检执行失败（platform={sys.platform}）：{exc}；"
            "请确认系统沙箱工具可用（Ubuntu 需执行 sudo apt-get install -y bubblewrap）"
        ) from exc
    finally:
        shutil.rmtree(probe_dir, ignore_errors=True)
        if socket_dir is not None:
            shutil.rmtree(socket_dir, ignore_errors=True)


class _WorkspacePathMixin:
    """为 FilesystemBackend 全部 7 个异步文件方法复用单一 `_guard_path` 守卫与物理路径锁。"""

    def _init_workspace_guard(
        self,
        root_dir: Path,
        *,
        readonly_roots: tuple[Path, ...] = (),
        known_roots: tuple[Path, ...] = (),
    ) -> None:
        """初始化后端物理根目录、只读边界与宿主绝对路径检查清单。"""
        self._guard_root = root_dir.resolve()
        self._readonly_roots = _dedupe_resolved(readonly_roots)
        self._known_roots = _dedupe_resolved((self._guard_root, *known_roots))

    def _check_path(
        self,
        file_path: str,
        *,
        write: bool = False,
        delete: bool = False,
        allow_dir: bool = False,
    ) -> Path:
        """委托 `_guard_path` 执行当前后端根下的统一路径边界校验。"""
        return _guard_path(
            file_path,
            root=self._guard_root,
            known_roots=self._known_roots,
            readonly_roots=self._readonly_roots,
            write=write,
            delete=delete,
            allow_dir=allow_dir,
        )

    async def als(self, path: str) -> LsResult:
        """异步列目录前校验虚拟路径边界。"""
        try:
            self._check_path(path, allow_dir=True)
        except (OSError, RuntimeError, ValueError) as exc:
            return LsResult(error=f"Error listing '{path}': {exc}")
        return await super().als(path)

    async def aglob(self, pattern: str, path: str = "/") -> GlobResult:
        """异步通配查找前校验起点虚拟路径边界。"""
        try:
            self._check_path(path, allow_dir=True)
        except (OSError, RuntimeError, ValueError) as exc:
            return GlobResult(error=f"Error globbing '{path}': {exc}")
        return await super().aglob(pattern, path=path)

    async def agrep(
        self,
        pattern: str,
        path: str | None = None,
        glob: str | None = None,
        *,
        max_count: int | None = None,
        context_lines: int = 0,
    ) -> GrepResult:
        """异步字面量检索前校验起点虚拟路径边界。"""
        target = path or "/"
        try:
            self._check_path(target, allow_dir=True)
        except (OSError, RuntimeError, ValueError) as exc:
            return GrepResult(error=f"Error searching '{target}': {exc}", matches=[])
        return await super().agrep(
            pattern, path=target, glob=glob, max_count=max_count, context_lines=context_lines,
        )

    async def aread(self, file_path: str, offset: int = 0, limit: int = 2000) -> ReadResult:
        """异步读取文件前校验边界与单硬链接。"""
        try:
            self._check_path(file_path)
        except (OSError, RuntimeError, ValueError) as exc:
            return ReadResult(error=f"Error reading file '{file_path}': {exc}")
        return await super().aread(file_path, offset=offset, limit=limit)

    async def awrite(self, file_path: str, content: str) -> WriteResult:
        """异步写入文件前校验边界并按物理路径串行加锁。"""
        try:
            resolved = self._check_path(file_path, write=True)
        except (OSError, RuntimeError, ValueError) as exc:
            return WriteResult(error=f"Error writing file '{file_path}': {exc}")
        async with path_lock(resolved):
            return await await_uninterruptible(super().awrite(file_path, content))

    async def aedit(
        self,
        file_path: str,
        old_string: str,
        new_string: str,
        replace_all: bool = False,
    ) -> EditResult:
        """异步局部编辑文件前校验边界并按物理路径串行加锁。"""
        try:
            resolved = self._check_path(file_path, write=True)
        except (OSError, RuntimeError, ValueError) as exc:
            return EditResult(error=f"Error editing file '{file_path}': {exc}")
        async with path_lock(resolved):
            return await await_uninterruptible(
                super().aedit(file_path, old_string, new_string, replace_all=replace_all)
            )

    async def adelete(self, file_path: str) -> DeleteResult:
        """异步删除文件或只 unlink 符号链接本身，避免跟随外部目标。"""
        try:
            resolved = self._check_path(file_path, delete=True)
            if resolved.is_symlink():
                resolved.unlink()
                return DeleteResult(path=file_path)
        except (OSError, RuntimeError, ValueError) as exc:
            return DeleteResult(error=f"Error deleting '{file_path}': {exc}")
        async with path_lock(resolved):
            return await await_uninterruptible(super().adelete(file_path))


class WorkspaceFilesystemBackend(_WorkspacePathMixin, FilesystemBackend):
    """挂载在只读技能或记忆根上的工作区后端。"""

    def __init__(
        self,
        root_dir: Path,
        *,
        known_roots: tuple[Path, ...] = (),
        **kwargs: Any,
    ) -> None:
        """初始化只读挂载文件系统后端并启用统一边界守卫。"""
        super().__init__(root_dir=root_dir, **kwargs)
        resolved = root_dir.resolve()
        self._init_workspace_guard(resolved, readonly_roots=(resolved,), known_roots=known_roots)


async def _read_bounded_stream(
    stream: asyncio.StreamReader | None,
    limit: int,
) -> tuple[bytes, bool]:
    """增量读取子进程管道，超过上限后仅排空不缓存在内存中。"""
    if stream is None:
        return b"", False
    chunks: list[bytes] = []
    buffered = 0
    truncated = False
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
    """排空子进程管道至 EOF，确认同组后代已关闭输出。"""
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
    return proc.returncode is None or _signal_process_group(proc.pid, 0)


async def _wait_group_exit(
    proc: asyncio.subprocess.Process,
    pgid: int,
    timeout: float,
) -> bool:
    """在截止时间内等待主进程回收、管道关闭且整个进程组完全退出。"""
    clamped = max(0.0, timeout)
    deadline = time.monotonic() + clamped
    try:
        await asyncio.wait_for(
            asyncio.gather(proc.wait(), _drain_pipe(proc.stdout), _drain_pipe(proc.stderr)),
            timeout=clamped,
        )
    except TimeoutError:
        return False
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
    """终止单个前台命令及其完整子进程组并等待回收。"""
    if not _is_process_group_alive(proc):
        return
    pgid = proc.pid
    _signal_process_group(pgid, signal.SIGTERM)
    if await _wait_group_exit(proc, pgid, grace_seconds):
        return
    _signal_process_group(pgid, signal.SIGKILL)
    await _wait_group_exit(proc, pgid, 2.0)


class ProcessTracker:
    """维护单轮运行创建的活跃进程组集合，仅在整个进程组确认退出后解除所有权。"""

    def __init__(self) -> None:
        """初始化当前运行独占的活跃进程表。"""
        self._active: set[asyncio.subprocess.Process] = set()

    def register(self, proc: asyncio.subprocess.Process) -> None:
        """登记当前运行启动的前台子进程组。"""
        self._active.add(proc)

    def unregister_if_gone(self, proc: asyncio.subprocess.Process) -> bool:
        """仅当主进程与同组后代全部退出后解除登记。"""
        if _is_process_group_alive(proc):
            return False
        self._active.discard(proc)
        return True

    async def terminate_all(self) -> None:
        """终止本轮全部仍存活的进程组并等待回收。"""
        procs = list(self._active)
        if not procs:
            return
        tasks = [asyncio.create_task(terminate_process_group(proc)) for proc in procs]
        try:
            await await_uninterruptible(asyncio.gather(*tasks, return_exceptions=True))
        finally:
            for proc in procs:
                self._active.discard(proc)


class AsyncLocalShellBackend(_WorkspacePathMixin, LocalShellBackend):
    """基于 OS 内核沙箱与异步子进程的本地 Shell 后端，取消/超时时回收整个进程组。"""

    def __init__(
        self,
        *,
        policy: SandboxPolicy,
        process_tracker: ProcessTracker | None = None,
        **kwargs: Any,
    ) -> None:
        """绑定必填沙箱策略与可选进程组跟踪器。"""
        super().__init__(root_dir=policy.workspace_dir, **kwargs)
        self.policy = policy
        self._process_tracker = process_tracker
        self._init_workspace_guard(
            policy.workspace_dir,
            readonly_roots=policy.readonly_subpaths,
            known_roots=policy.known_roots,
        )

    async def aexecute(
        self,
        command: str,
        *,
        timeout: int | None = None,
    ) -> ExecuteResponse:
        """在 OS 级沙箱内异步执行前台 Shell 命令；取消或超时时回收整个进程组。"""
        if not command or not isinstance(command, str):
            return ExecuteResponse(
                output="Error: Command must be a non-empty string.",
                exit_code=1,
                truncated=False,
            )

        effective_timeout = timeout if timeout is not None else self._default_timeout
        if effective_timeout <= 0:
            raise ValueError(f"timeout must be positive, got {effective_timeout}")

        try:
            argv = wrap_exec_command(["/bin/sh", "-c", command], self.policy)
        except SandboxUnavailableError as exc:
            return ExecuteResponse(output=f"沙箱不可用：{exc}", exit_code=1, truncated=False)

        proc: asyncio.subprocess.Process | None = None
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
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
                        _read_bounded_stream(proc.stdout, self._max_output_bytes),
                        _read_bounded_stream(proc.stderr, self._max_output_bytes),
                        proc.wait(),
                    ),
                    timeout=effective_timeout,
                )
            except TimeoutError:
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
                stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()
                if stderr_text:
                    output_parts.extend(f"[stderr] {line}" for line in stderr_text.split("\n"))

            output = "\n".join(output_parts) if output_parts else "<no output>"
            truncated = stdout_truncated or stderr_truncated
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
            if proc is not None:
                with contextlib.suppress(asyncio.CancelledError):
                    await await_uninterruptible(terminate_process_group(proc))
            raise
        except Exception as exc:
            if proc is not None:
                await await_uninterruptible(terminate_process_group(proc))
            return ExecuteResponse(
                output=f"Error executing command ({type(exc).__name__}): {exc}",
                exit_code=1,
                truncated=False,
            )
        finally:
            if proc is not None and self._process_tracker is not None:
                self._process_tracker.unregister_if_gone(proc)


def build_backend(
    policy: SandboxPolicy,
    *,
    shell_timeout: int | None = None,
    process_tracker: ProcessTracker | None = None,
) -> CompositeBackend:
    """装配主 Agent 后端：创建工作区目录、挂载只读技能/记忆并启用 OS 级沙箱 Shell。"""
    workspace = policy.workspace_dir
    for name in ("attachments", "output", ".temp"):
        (workspace / name).mkdir(parents=True, exist_ok=True)
    _ensure_socket_dir(policy.socket_dir)
    # 避免继承仓库根 package.json 的 ESM 类型，技能脚本默认按 CommonJS 运行。
    workspace_package = workspace / "package.json"
    if not workspace_package.exists():
        workspace_package.write_text(
            json.dumps({"private": True, "type": "commonjs"}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

    routes = {
        prefix: WorkspaceFilesystemBackend(root_dir=root, known_roots=policy.known_roots)
        for prefix, root in policy.mounts.items()
    }
    timeout = settings.agent.execution.shell_timeout if shell_timeout is None else shell_timeout
    backend = AsyncLocalShellBackend(
        policy=policy,
        timeout=timeout,
        inherit_env=False,
        env=policy.shell_env(),
        process_tracker=process_tracker,
    )
    return CompositeBackend(default=backend, routes=routes)
