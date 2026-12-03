"""会话工作区、个人记忆与只读附件、技能的路径处理和后端路由。

工作区作为默认后端承接 Shell；附件、技能和记忆按真实目录挂载。
每轮直接创建 CompositeBackend，命令初始目录是本轮工作区；不提供宿主机沙箱隔离。
"""

from __future__ import annotations

import asyncio
import mimetypes
import os
import shutil
import signal
import stat
import sys
import tempfile
import time
from collections.abc import Awaitable, Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock, RLock
from typing import Any
from weakref import WeakValueDictionary
from uuid import uuid4

from deepagents.backends import CompositeBackend, FilesystemBackend, LocalShellBackend
from deepagents.backends.protocol import (
    DeleteResult,
    EditResult,
    ExecuteResponse,
    FileUploadResponse,
    WriteResult,
)
from deepagents.backends.utils import perform_string_replacement


def guess_mime(filename: str) -> str:
    """使用标准库识别文件类型，仅补充业务专用格式。"""
    if Path(filename).suffix.lower() == ".excalidraw":
        return "application/json"
    return mimetypes.guess_type(filename)[0] or "application/octet-stream"


class UnsafePathError(Exception):
    """非法路径片段、目录穿越（`..`）或符号链接越界逃逸异常。"""


class ExecutionUnavailableError(RuntimeError):
    """缺少 Bash 或必要的进程清理能力。"""


# 单个产物下载上限，避免把超大生成文件通过 HTTP 传输。
MAX_OUTPUT_BYTES = 128 * 1024 * 1024

# 挂载目录的旧虚拟写法，不能被当成工作区相对路径。
_MOUNT_ALIASES = frozenset({"skills", "memory", "attachments"})


@dataclass(frozen=True)
class ChatPrincipal:
    """单轮 Agent 执行的用户身份及会话、记忆目录。"""

    user_id: str
    conversation_id: str
    workspace_dir: Path
    memory_dir: Path


@dataclass
class FileWriteResult(WriteResult):
    """在锁内确认的文件写入回执，长度单位统一为字节。"""

    written_bytes: int = 0
    size_bytes: int = 0


def safe_join(root: Path, *segments: str) -> Path:
    """将多段不可信路径拼接至 root 下，通过逐段检查与 `resolve().relative_to` 阻断目录穿越和软链接逃逸。"""
    base = root.resolve()
    cur = base
    for raw in segments:
        part = raw.strip()
        if not part or part in {".", ".."} or "\x00" in part:
            raise UnsafePathError(f"非法路径片段: {raw!r}")
        rel = Path(part.replace("\\", "/"))
        if rel.is_absolute() or ".." in rel.parts:
            raise UnsafePathError(f"禁止路径穿越: {raw!r}")
        cur = cur / rel
    resolved = cur.resolve()
    try:
        # 字符串不含 .. 仍可能通过符号链接越界，因此检查解析后的真实路径是否位于根目录内。
        resolved.relative_to(base)
    except ValueError as exc:
        raise UnsafePathError(f"路径越界: {resolved}") from exc
    return resolved


def clean_shell_env(workspace_dir: Path, skills_dir: Path) -> dict[str, str]:
    """构造固定的最小 Shell 环境，不接受配置或调用方追加宿主环境变量。

    只保留运行工具所需的 PATH、语言区域、时区和 NODE_PATH；会话目录相关
    变量由后端统一覆盖，避免把 API Key 等宿主环境变量意外传给命令。
    """
    env = {
        key: os.environ[key]
        for key in ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "NODE_PATH")
        if key in os.environ
    }
    env.setdefault("PATH", os.defpath)
    env.update(
        WORKSPACE=str(workspace_dir.resolve()),
        SKILLS_DIR=str(skills_dir.resolve()),
        SERVER_DIR=str(Path(__file__).resolve().parents[2]),
        SERVER_PYTHON=str(sys.executable),
        HOME=str(Path.home()),
        TMPDIR=str(workspace_dir / ".tmp"),
        GIT_CEILING_DIRECTORIES=str(workspace_dir),
    )
    return env


# 弱引用表只协调进程内文件操作，不保存请求身份；同一路径的并发操作共用一把锁。
_file_locks: WeakValueDictionary[Path, RLock] = WeakValueDictionary()
_file_locks_guard = Lock()


@contextmanager
def _lock_file(path: Path) -> Iterator[None]:
    """串行化同一物理路径的创建、追加和读改写，线程取消后仍由持锁线程负责释放。"""
    with _file_locks_guard:
        lock = _file_locks.get(path)
        if lock is None:
            lock = RLock()
            _file_locks[path] = lock
    with lock:
        yield


class _FileBackend(FilesystemBackend):
    """在官方路径解析上提供原子写入与同路径串行修改。"""

    def __init__(
        self,
        *,
        pending: set[asyncio.Task[Any]],
        readonly_roots: tuple[Path, ...] = (),
        **kwargs: Any,
    ) -> None:
        """共享本轮磁盘任务集合，取消后由运行清理等待实际写入结束。"""
        super().__init__(**kwargs)
        self.pending = pending
        self.readonly_roots = tuple(root.resolve() for root in readonly_roots)
        # 工作区本身与只读挂载都可能被直接引用为真实绝对路径。
        self.authorized_roots = (self.cwd.resolve(), *self.readonly_roots)

    async def run_file(self, operation: Callable[..., Any], *args: Any) -> Any:
        """在线程执行文件操作，协程取消不丢失实际任务的生命周期。"""
        task = asyncio.create_task(asyncio.to_thread(operation, *args))
        self.pending.add(task)
        try:
            # 取消只中断等待；线程仍可能提交文件，保留在 pending 中交由 close 等待。
            result = await asyncio.shield(task)
        except Exception:
            self.pending.remove(task)
            raise
        else:
            self.pending.remove(task)
            return result

    async def awrite(self, file_path: str, content: str, overwrite: bool = False) -> FileWriteResult:
        """执行可追踪的原子创建或显式覆盖。"""
        return await self.run_file(self.write, file_path, content, overwrite)

    async def aappend(self, file_path: str, content: str, offset: int) -> FileWriteResult:
        """执行带字节位置校验的原子追加。"""
        return await self.run_file(self.append, file_path, content, offset)

    async def aedit(
        self, file_path: str, old_string: str, new_string: str, replace_all: bool = False
    ) -> EditResult:
        """执行可追踪的串行读改写。"""
        return await self.run_file(self.edit, file_path, old_string, new_string, replace_all)

    async def adelete(self, file_path: str) -> DeleteResult:
        """等待删除实际完成后返回。"""
        return await self.run_file(self.delete, file_path)

    async def aupload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        """跟踪框架归档文件的写入任务。"""
        return await self.run_file(self.upload_files, files)

    def _raw_target(self, key: str) -> Path:
        """把工具参数还原成未解析的目标路径，统一相对路径与前导斜杠虚拟路径。

        框架的文件工具会先用 `validate_path` 把 `output/a.py` 规范成 `/output/a.py`。
        在虚拟模式下该前导斜杠始终表示挂载根，直接交给官方解析即可；
        在工作区后端里，它可能只是相对路径的虚拟形式，也可能是授权范围内的真实路径。

        Args:
            key: 工具收到的路径参数。

        Returns:
            尚未解析符号链接的目标路径。

        Raises:
            UnsafePathError: 路径是挂载别名的旧虚拟写法，不能绕过真实权限边界。
        """
        if self.virtual_mode:
            return Path(key)
        path = Path(key)
        if path.is_absolute():
            resolved = path.resolve()
            if any(resolved.is_relative_to(root) for root in self.authorized_roots):
                return path
            # 宿主机上真实存在的绝对路径保持原语义，越界时由边界检查拒绝。
            if resolved.exists():
                return path
            if str(key).lstrip("/").split("/", 1)[0] in _MOUNT_ALIASES:
                # `/skills/...`、`/memory/...` 之类的旧虚拟写法不能当成工作区相对路径，
                # 否则会静默改到工作区里的同名文件，掩盖真实的权限边界。
                raise UnsafePathError(f"请使用真实路径访问挂载目录：{key}")
            if str(key).startswith("/workspace/"):
                # 宿主机根目录下的绝对路径不可能是会话相对路径，直接拒绝而不是重定向。
                raise UnsafePathError(f"路径不在授权目录内：{key}")
        # 其余前导斜杠路径是框架规范化后的虚拟路径，按会话工作区相对路径解析。
        return self.cwd / str(key).lstrip("/")

    def _resolve_path(self, key: str) -> Path:
        """解析工作区相对路径或授权范围内的真实绝对路径，禁止越界访问。

        Args:
            key: 相对当前工作区的路径，或授权范围内的真实绝对路径。

        Returns:
            通过物理目录边界检查的路径。

        Raises:
            UnsafePathError: 路径包含穿越片段或解析后越界。
        """
        try:
            path = super()._resolve_path(str(self._raw_target(key))).resolve()
        except ValueError as exc:
            raise UnsafePathError(str(exc)) from exc
        if not path.is_relative_to(self.cwd):
            raise UnsafePathError(f"路径不在授权目录内：{path}；当前工作目录：{self.cwd}")
        return path

    def write_path(self, file_path: str) -> Path:
        """在写入前校验物理路径及保护目录祖先，阻止挂载别名和递归删除绕过只读边界。"""
        path = self._resolve_path(file_path)
        for root in self.readonly_roots:
            if path.is_relative_to(root) or root.is_relative_to(path):
                raise PermissionError("附件与技能目录只读，请先复制到工作区再修改")
        if path.is_file() and path.stat().st_nlink > 1:
            raise PermissionError("禁止修改硬链接，请先复制为独立文件")
        return path

    def delete(self, file_path: str) -> DeleteResult:
        """删除前检查只读目录及其祖先，其余删除行为沿用框架。"""
        try:
            path = self.write_path(file_path)
        except PermissionError as exc:
            return DeleteResult(error=str(exc))
        with _lock_file(path):
            return super().delete(file_path)

    def upload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        """逐文件校验物理写入位置，保留批量上传的顺序与错误结果。"""
        responses = []
        for path, content in files:
            try:
                self.write_path(path)
            except PermissionError:
                responses.append(FileUploadResponse(path=path, error="permission_denied"))
            else:
                with _lock_file(self._resolve_path(path)):
                    responses.extend(super().upload_files([(path, content)]))
        return responses

    def _commit_file(
        self, path: Path, content: bytes, *, create: bool = False, append: bool = False,
    ) -> int:
        """在调用方持有文件锁时写入临时文件，完整写入后原子发布。

        Args:
            path: 已校验的物理路径。
            content: 本次写入的 UTF-8 字节。
            create: 仅当目标不存在时发布，禁止覆盖。
            append: 先复制原文件，再写入当前片段。

        Returns:
            提交后的文件字节长度。
        """
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=path.parent, prefix=".write-", delete=False,
            ) as handle:
                temporary = Path(handle.name)
                if append:
                    with path.open("rb") as source:
                        shutil.copyfileobj(source, handle)
                handle.write(content)
                size = handle.tell()
                mode = 0o644 if create else stat.S_IMODE(path.stat().st_mode)
                os.fchmod(handle.fileno(), mode)
            if create:
                # link 原子发布且不覆盖已存在的目标；临时链接在 finally 删除。
                os.link(temporary, path)
            else:
                os.replace(temporary, path)
            return size
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def write(self, file_path: str, content: str, overwrite: bool = False) -> FileWriteResult:
        """默认原子创建新文件，显式 overwrite 时在文件锁内原子替换。"""
        path = self.write_path(file_path)
        data = content.encode("utf-8")
        with _lock_file(path):
            if path.exists() and not overwrite:
                return FileWriteResult(error="文件已存在；完整替换请显式 overwrite=True，局部修改用 edit_file。")
            try:
                size = self._commit_file(path, data, create=not path.exists())
            except FileExistsError:
                return FileWriteResult(error="文件已存在，未覆盖；请读取文件确认进度。")
        return FileWriteResult(path=file_path, written_bytes=len(data), size_bytes=size)

    def append(self, file_path: str, content: str, offset: int) -> FileWriteResult:
        """在同一文件锁内校验预期字节位置，再原子提交完整追加片段。

        Args:
            file_path: 已存在的常规文件路径。
            content: 原样追加的文本，换行由调用方提供。
            offset: 回执或文件系统确认的预期文件字节长度。

        Returns:
            新长度回执，或不产生写入的明确冲突错误。
        """
        path = self.write_path(file_path)
        original = self._raw_target(file_path)
        if original.is_symlink():
            return FileWriteResult(error=f"禁止通过符号链接追加写入: '{file_path}'")
        with _lock_file(path):
            if not path.exists():
                return FileWriteResult(error=f"文件不存在，无法追加: '{file_path}'。请先使用 write_file 创建文件。")
            if not path.is_file():
                return FileWriteResult(error=f"目标路径不是常规文件: '{file_path}'")
            size = path.stat().st_size
            if offset != size:
                tail_preview = ""
                if size > 0:
                    read_size = min(size, 2048)
                    with path.open("rb") as handle:
                        handle.seek(size - read_size)
                        tail_lines = handle.read(read_size).decode("utf-8", errors="replace").splitlines()[-5:]
                    if tail_lines:
                        tail_preview = "\n文件末尾预览：\n" + "\n".join(tail_lines)
                return FileWriteResult(
                    error=(
                        f"追加位置冲突：offset={offset}，当前 size_bytes={size}。未写入；"
                        "请先核对当前进度，不要仅更新 offset 后重放原片段。"
                        + tail_preview
                    ),
                    size_bytes=size,
                )
            data = content.encode("utf-8")
            size = self._commit_file(path, data, append=True)
        return FileWriteResult(path=file_path, written_bytes=len(data), size_bytes=size)

    def edit(
        self,
        file_path: str,
        old_string: str,
        new_string: str,
        replace_all: bool = False,
    ) -> EditResult:
        """在同一把文件锁内读取、执行官方精确替换并原子写回。

        Args:
            file_path: 需要修改的已有文件。
            old_string: 精确匹配的原文本。
            new_string: 替换后的文本。
            replace_all: 是否替换全部匹配位置。

        Returns:
            文件路径与替换次数，或官方替换策略给出的错误。
        """
        path = self.write_path(file_path)
        with _lock_file(path):
            text = path.read_bytes().decode("utf-8")
            replacement = perform_string_replacement(text, old_string, new_string, replace_all)
            if isinstance(replacement, str):
                return EditResult(error=replacement)
            content, occurrences = replacement
            self._commit_file(path, content.encode("utf-8"))
            return EditResult(path=file_path, occurrences=occurrences)


class _ShellBackend(_FileBackend, LocalShellBackend):
    """在会话目录执行宿主机命令，提供输出限额、取消和进程组清理。"""

    def __init__(
        self, *, record_execution: Callable[[dict[str, Any]], Awaitable[None]] | None,
        **kwargs: Any,
    ) -> None:
        """共享进程监管，并按需向应用报告命令起止记录。"""
        super().__init__(**kwargs)
        self.record_execution = record_execution
        self.executions: set[asyncio.Task] = set()

    async def aexecute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
        """执行 Bash、保存完整日志并保留有界摘要，结束时回收同组后台进程。

        Args:
            command: 经过工具预检的命令文本。
            timeout: 本次命令超时，未指定时使用配置值。

        Returns:
            保留实际退出码的执行结果。

        Raises:
            ExecutionUnavailableError: 缺少 Bash 或进程组清理能力。
            TimeoutError: 命令超时。
        """
        executable = shutil.which("bash", path=self._env["PATH"])
        if executable is None:
            raise ExecutionUnavailableError("执行环境需要 Bash 和进程组清理支持")
        seconds = self._default_timeout if timeout is None else timeout
        if seconds <= 0:
            raise ValueError("timeout 必须为正数")
        owner = asyncio.current_task()
        assert owner is not None
        process = None
        reader = None
        output = bytearray()
        truncated = False
        started = time.monotonic()
        deadline = asyncio.timeout(seconds)
        execution_id = str(uuid4())
        log_dir = self.cwd / ".executions"
        log_dir.mkdir(exist_ok=True)
        log_path = log_dir / f"{execution_id}.log"
        log = log_path.open("wb")
        self.executions.add(owner)
        status = "failed"
        try:
            if self.record_execution is not None:
                await self.record_execution({"id": execution_id, "command": command, "status": "running"})
            spawning = asyncio.create_task(
                asyncio.create_subprocess_exec(
                    executable,
                    "--noprofile",
                    "--norc",
                    "-o", "pipefail",
                    "-c",
                    command,
                    cwd=self.cwd,
                    env=self._env,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                    start_new_session=True,
                )
            )
            try:
                process = await asyncio.shield(spawning)
            except asyncio.CancelledError:
                process = await spawning
                raise
            except OSError as exc:
                raise ExecutionUnavailableError("无法启动 Bash 执行环境") from exc

            stream = process.stdout
            assert stream is not None

            async def read_output() -> None:
                """持续排空并写入完整日志，只对内存摘要截取首尾。"""
                nonlocal truncated
                while chunk := await stream.read(8192):
                    log.write(chunk)
                    log.flush()
                    output.extend(chunk)
                    if len(output) > self._max_output_bytes:
                        # 上限内同时保留开头与末尾，避免最后的真实错误被前面的目录列表吞掉。
                        head = self._max_output_bytes // 2
                        tail = self._max_output_bytes - head
                        del output[head : len(output) - tail]
                        truncated = True

            reader = asyncio.create_task(read_output())
            async with deadline:
                await asyncio.gather(process.wait(), asyncio.shield(reader))
            status = "completed" if process.returncode == 0 else "failed"
        except asyncio.CancelledError:
            status = "cancelled"
            raise
        except TimeoutError as exc:
            if not deadline.expired():
                raise
            status = "timed_out"
            # 输出线程仍由 finally 排空；异常附注在清理完成后补上末尾输出。
            raise TimeoutError(
                f"Shell 命令在 {seconds:g} 秒内未结束；实际耗时 {time.monotonic() - started:.2f} 秒；执行 {execution_id}；完整日志 {log_path}"
            ) from exc
        finally:
            try:
                if process is not None:
                    # 正常退出也回收后台子进程，避免运行结束后继续修改文件。
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    await process.wait()
                if reader is not None:
                    await reader
                if deadline.expired():
                    error = sys.exception()
                    if error is not None:
                        captured = output.decode("utf-8", errors="replace")
                        head, tail = captured[:400], captured[-400:]
                        excerpt = captured if len(captured) <= 800 else head + "\n…\n" + tail
                        error.add_note("命令：" + command[:300])
                        error.add_note("已有输出：\n" + excerpt)
            finally:
                log.close()
                try:
                    if self.record_execution is not None:
                        await self.record_execution({
                            "id": execution_id, "command": command, "status": status,
                            "exit_code": process.returncode if process is not None else None,
                            "elapsed_ms": int((time.monotonic() - started) * 1000),
                        })
                finally:
                    self.executions.discard(owner)
        assert process is not None
        text = output.decode("utf-8", errors="replace") or "<no output>"
        if truncated:
            head = self._max_output_bytes // 2
            text = (
                output[:head].decode("utf-8", errors="replace")
                + "\n... Output truncated. ...\n"
                + output[head:].decode("utf-8", errors="replace")
            )
        text += f"\nExecution: {execution_id}\nFull log: {log_path}"
        return ExecuteResponse(output=text, exit_code=process.returncode, truncated=truncated)


class _ReadOnlyBackend(_FileBackend):
    """附件与技能共用的只读文件后端，保留全部读取和检索能力。"""

    _DENY_MSG = "当前后端只读，禁止修改；附件与技能原件如需修改，请先复制到当前工作区。"

    def write(self, file_path: str, content: str, overwrite: bool = False) -> FileWriteResult:
        """拒绝在只读目录下新建或覆写文件。"""
        return FileWriteResult(error=self._DENY_MSG)

    def append(self, file_path: str, content: str, offset: int) -> FileWriteResult:
        """拒绝向只读目录下的文件追加写入内容。"""
        return FileWriteResult(error=self._DENY_MSG)

    def edit(
        self,
        file_path: str,
        old_string: str,
        new_string: str,
        replace_all: bool = False,
    ) -> EditResult:
        """拒绝在只读目录下局部编辑文件。"""
        return EditResult(error=self._DENY_MSG)

    def delete(self, file_path: str) -> DeleteResult:
        """拒绝删除只读目录下的文件。"""
        return DeleteResult(error=self._DENY_MSG)

    def upload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        """拒绝向只读目录批量上传写入二进制文件。"""
        return [FileUploadResponse(path=p, error="permission_denied") for p, _ in files]


class WorkspaceBackend(CompositeBackend):
    """仅扩展官方组合后端缺失的追加入口和本轮磁盘任务清理。"""

    default: _FileBackend

    def for_subagent(self, principal: ChatPrincipal, *, readonly: bool) -> WorkspaceBackend:
        """派生不含长期记忆挂载的子代理视图，复用本轮磁盘任务监管。

        Args:
            principal: 当前会话的身份和目录。
            readonly: Explorer 使用只读默认后端；Worker 共享命令执行后端。

        Returns:
            独立路由视图；文件工具不能访问记忆，Shell 仍使用服务账户权限。
        """
        memory_route = str(principal.memory_dir.resolve()) + "/"
        return WorkspaceBackend(
            default=(
                _ReadOnlyBackend(
                    root_dir=principal.workspace_dir, virtual_mode=False,
                    pending=self.default.pending,
                )
                if readonly else self.default
            ),
            routes={path: backend for path, backend in self.routes.items() if path != memory_route},
            artifacts_root=str(principal.workspace_dir.resolve()),
        )

    async def awrite(self, file_path: str, content: str, overwrite: bool = False) -> FileWriteResult:
        """路由明确的创建或原子覆盖写入，保留物理路径权限与文件锁。"""
        backend, path = self._get_backend_and_key(file_path)
        assert isinstance(backend, _FileBackend)
        result = await backend.awrite(path, content, overwrite)
        if result.path is not None:
            result.path = file_path
        return result

    def append(self, file_path: str, content: str, offset: int) -> FileWriteResult:
        """按框架挂载规则路由追加，不另建一套路径规则。"""
        backend, path = self._get_backend_and_key(file_path)
        assert isinstance(backend, _FileBackend)
        result = backend.append(path, content, offset)
        if result.path is not None:
            result.path = file_path
        return result

    async def aappend(self, file_path: str, content: str, offset: int) -> FileWriteResult:
        """异步追加并保留调用方使用的真实路径。"""
        backend, path = self._get_backend_and_key(file_path)
        assert isinstance(backend, _FileBackend)
        result = await backend.aappend(path, content, offset)
        if result.path is not None:
            result.path = file_path
        return result

    def file_size(self, file_path: str) -> int | None:
        """按挂载规则返回授权常规文件的字节数，不存在或无权访问时返回 None。"""
        try:
            backend, path = self._get_backend_and_key(file_path)
            assert isinstance(backend, _FileBackend)
            resolved = backend._resolve_path(path)
            return resolved.stat().st_size if resolved.is_file() else None
        except (OSError, UnsafePathError):
            return None

    async def close(self) -> None:
        """等候本轮已开始的磁盘任务，不能让取消后的线程失去监管。"""
        executions = tuple(self.default.executions) if isinstance(self.default, _ShellBackend) else ()
        for task in executions:
            if not task.cancelling():
                task.cancel()
        if executions:
            await asyncio.gather(*executions, return_exceptions=True)
        pending = self.default.pending
        if pending:
            results = await asyncio.gather(*tuple(pending), return_exceptions=True)
            for result in results:
                if isinstance(result, BaseException):
                    raise result


def build_backend(
    principal: ChatPrincipal,
    *,
    skills_dir: Path,
    shell_timeout: int,
    record_execution: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
) -> WorkspaceBackend:
    """直接创建当前会话工作区、只读附件、只读技能和个人记忆挂载。

    Args:
        principal: 已认证身份与本轮目录。
        skills_dir: 系统技能目录。
        shell_timeout: 默认命令超时。
        record_execution: 应用的执行记录回调；独立文件工具测试无需连接数据库。

    Returns:
        只属于本轮、可供主代理和子代理共享的后端。
    """
    pending: set[asyncio.Task[Any]] = set()
    for directory in (principal.workspace_dir, principal.memory_dir):
        directory.mkdir(parents=True, exist_ok=True)
    for name in ("attachments", "output", ".tmp"):
        (principal.workspace_dir / name).mkdir(exist_ok=True)
    return WorkspaceBackend(
        default=_ShellBackend(
            record_execution=record_execution,
            root_dir=principal.workspace_dir,
            virtual_mode=False,
            timeout=shell_timeout,
            env=clean_shell_env(principal.workspace_dir, skills_dir),
            inherit_env=False,
            readonly_roots=(principal.workspace_dir / "attachments", skills_dir),
            pending=pending,
        ),
        routes={
            # 对外使用真实目录；路由剥离前缀后，框架仅在挂载内部解析后缀。
            str((principal.workspace_dir / "attachments").resolve())
            + "/": _ReadOnlyBackend(
                root_dir=principal.workspace_dir / "attachments", virtual_mode=True, pending=pending
            ),
            str(skills_dir.resolve()) + "/": _ReadOnlyBackend(
                root_dir=skills_dir, virtual_mode=True, pending=pending
            ),
            str(principal.memory_dir.resolve()) + "/": _FileBackend(
                root_dir=principal.memory_dir, virtual_mode=True, pending=pending
            ),
        },
        artifacts_root=str(principal.workspace_dir.resolve()),
    )


@dataclass(frozen=True)
class OutputFileEntry:
    """会话 output 目录内可下载常规文件的元数据快照。"""

    name: str
    path: str
    size: int
    modified_at: datetime


def list_output_files(
    workspace_root: Path, user_id: str, conversation_id: str
) -> list[OutputFileEntry]:
    """递归列出 output 内非隐藏、非链接的常规文件，路径相对于 output。"""
    # 先保留 output 这一层的原始路径，resolve 后再判断会丢失符号链接信息。
    output = safe_join(workspace_root, user_id, conversation_id) / "output"
    if not output.exists() or output.is_symlink():
        return []
    entries: list[OutputFileEntry] = []
    for directory, dirs, files in os.walk(output, followlinks=False):
        base = Path(directory)
        dirs[:] = [
            name for name in dirs if not name.startswith(".") and not (base / name).is_symlink()
        ]
        for name in files:
            child = base / name
            if name.startswith(".") or child.is_symlink() or not child.is_file():
                continue
            info = child.stat()
            if not 0 < info.st_size <= MAX_OUTPUT_BYTES:
                continue
            entries.append(
                OutputFileEntry(
                    name=name,
                    path=child.relative_to(output).as_posix(),
                    size=info.st_size,
                    modified_at=datetime.fromtimestamp(info.st_mtime, tz=timezone.utc),
                )
            )
    entries.sort(key=lambda item: item.modified_at, reverse=True)
    return entries


def resolve_output_file(
    workspace_root: Path, user_id: str, conversation_id: str, file_path: str
) -> Path:
    """仅允许下载 output 内非隐藏、逐段无符号链接且不超限的常规文件。"""
    output = safe_join(workspace_root, user_id, conversation_id) / "output"
    if output.is_symlink():
        raise UnsafePathError("产物目录不允许符号链接")
    # 必须与 safe_join 使用同一份路径文本，避免前导空格绕过隐藏项和链接检查。
    file_path = file_path.strip().replace("\\", "/")
    current = output
    for part in Path(file_path).parts:
        current /= part
        if part.startswith(".") or current.is_symlink():
            raise UnsafePathError("产物路径不允许隐藏项或符号链接")
    resolved = safe_join(output, file_path)
    if not resolved.is_file():
        raise FileNotFoundError("产物不存在或文件已丢失")
    if not 0 < resolved.stat().st_size <= MAX_OUTPUT_BYTES:
        raise UnsafePathError("产物为空或超过大小上限")
    return resolved
