"""DeepAgents 文件系统、Shell 与角色权限装配。"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import signal
import time
from pathlib import Path
from typing import Any, Literal

from deepagents.backends import CompositeBackend, FilesystemBackend, LocalShellBackend
from deepagents.backends.utils import validate_path
from deepagents.backends.protocol import ExecuteResponse
from deepagents.middleware.filesystem import FilesystemPermission

from app.agent.runtime.contracts import ChatPrincipal
from app.storage.workspace import await_uninterruptible

# 子进程环境变量敏感名黑名单：剔除业务与供应商密钥，完整保留运行环境与工具链路径。
_SENSITIVE_ENV_RE = re.compile(
    r"^(?:MENTORLY_.*|.*(?:API_KEY|SECRET|PASSWORD|PASSWD|ACCESS_TOKEN|REFRESH_TOKEN|AUTH_TOKEN)|DATABASE_URL|DB_URL)$",
    re.IGNORECASE,
)


def sanitize_shell_env(source: dict[str, str] | None = None) -> dict[str, str]:
    """复制环境变量并按黑名单移除敏感密钥，保留全部系统与工具链运行变量。"""
    env = os.environ if source is None else source
    # 采用黑名单而非白名单：子进程仍能继承 PATH、HOME、代理等工具链变量，只剔除密钥。
    return {key: value for key, value in env.items() if not _SENSITIVE_ENV_RE.match(key)}


# 由 Agent 装配时传给官方 FilesystemMiddleware。
WORKSPACE_PERMISSIONS = [
    FilesystemPermission(
        operations=["write"],
        paths=["/attachments/**", "/skills/**"],
        mode="deny",
    ),
]


def resolve_target(path: str, backend: CompositeBackend) -> Path:
    """通过当前角色的挂载表，将虚拟文件名解析到授权目录。"""
    routed, key = backend._get_backend_and_key(validate_path(path))
    if not isinstance(routed, FilesystemBackend):
        raise ValueError(f"路径未挂载到文件系统后端: {path}")
    return routed._resolve_path(key)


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


class AsyncLocalShellBackend(LocalShellBackend):
    """基于原生异步子进程的本地 Shell 后端，取消、超时与关闭时终止整个前台进程组。"""

    def __init__(
        self,
        *,
        process_tracker: ProcessTracker | None = None,
        **kwargs: Any,
    ) -> None:
        """绑定本轮前台进程归属跟踪器并初始化原生 Shell 后端。"""
        super().__init__(**kwargs)
        self._process_tracker = process_tracker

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


def build_backend(
    principal: ChatPrincipal,
    *,
    skills_dir: Path,
    shell_timeout: int,
    role: Literal["tutor", "worker", "explorer"],
    process_tracker: ProcessTracker | None = None,
) -> CompositeBackend:
    """装配角色所需的原生后端；Explorer 只读，Tutor/Worker 默认启用脱敏环境本地 Shell。"""
    workspace = principal.workspace_dir
    # 三个基础目录由后端保证存在，模型无需先执行 mkdir 才能写入。
    for name in ("attachments", "output", ".temp"):
        (workspace / name).mkdir(parents=True, exist_ok=True)

    # 路由表把虚拟路径挂载到真实目录；附件与技能目录默认只读由权限中间件另行约束。
    routes = {
        "/attachments/": FilesystemBackend(root_dir=workspace / "attachments"),
        "/skills/": FilesystemBackend(root_dir=skills_dir),
    }
    if role == "tutor":
        # 只有 Tutor 需要读写长期记忆目录，子智能体不直接接触记忆文件。
        principal.memory_dir.mkdir(parents=True, exist_ok=True)
        routes["/memory/"] = FilesystemBackend(root_dir=principal.memory_dir)

    backend = (
        # Explorer 只读：使用纯文件系统后端，从根本上不提供命令执行能力。
        FilesystemBackend(root_dir=workspace)
        if role == "explorer"
        else AsyncLocalShellBackend(
            root_dir=workspace,
            timeout=shell_timeout,
            inherit_env=False,
            env=sanitize_shell_env(),
            process_tracker=process_tracker,
        )
    )
    return CompositeBackend(default=backend, routes=routes)
