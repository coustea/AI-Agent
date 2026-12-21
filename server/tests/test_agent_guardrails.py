"""进程组回收、工作区 Shell 预检与环境隔离回归测试。"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import pytest

from app.agent.sandbox import (
    AsyncLocalShellBackend,
    ProcessTracker,
    build_backend,
    check_shell_command,
)
from app.agent.execution.contracts import ChatPrincipal


async def _wait_for_child_and_pgid(
    child_pid_file: Path,
    tracker: ProcessTracker,
    timeout: float = 3.0,
) -> tuple[int, int]:
    """等待后台子进程写出 PID 并确认进程组已登记到 ProcessTracker。"""
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if child_pid_file.is_file() and tracker._active:
            raw = child_pid_file.read_text(encoding="utf-8").strip()
            if raw.isdigit():
                pgid = next(iter(tracker._active)).pid
                return pgid, int(raw)
        await asyncio.sleep(0.02)
    raise AssertionError("等待后台子进程启动及 ProcessTracker 登记超时")


def _assert_process_group_gone(pgid: int, child_pid: int) -> None:
    """断言整个 POSIX 进程组及后代进程均已彻底退出。"""
    with pytest.raises(ProcessLookupError):
        os.killpg(pgid, 0)
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX 进程组测试仅适用于类 Unix 系统")
async def test_posix_process_group_reaped_on_timeout(tmp_path: Path) -> None:
    """超时中断产生后台后代的命令后，进程组完全退出且 ProcessTracker 零残留。"""
    tracker = ProcessTracker()
    shell = AsyncLocalShellBackend(root_dir=tmp_path, timeout=1, inherit_env=True, process_tracker=tracker)
    child_pid_file = tmp_path / "child_timeout.pid"
    task = asyncio.create_task(shell.aexecute(
        "sh -c 'sleep 30 & echo $! > child_timeout.pid; wait'", timeout=1,
    ))
    pgid, child_pid = await _wait_for_child_and_pgid(child_pid_file, tracker)
    assert os.getpgid(child_pid) == pgid
    result = await task
    assert result.exit_code == 124 and "timed out" in result.output.lower()
    _assert_process_group_gone(pgid, child_pid)
    assert not tracker._active


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX 进程组测试仅适用于类 Unix 系统")
async def test_posix_process_group_reaped_on_cancel(tmp_path: Path) -> None:
    """asyncio.CancelledError 取消产生后台后代的命令后，进程组完全退出且零残留。"""
    tracker = ProcessTracker()
    shell = AsyncLocalShellBackend(root_dir=tmp_path, timeout=10, inherit_env=True, process_tracker=tracker)
    child_pid_file = tmp_path / "child_cancel.pid"
    task = asyncio.create_task(shell.aexecute(
        "sh -c 'sleep 30 & echo $! > child_cancel.pid; wait'", timeout=10,
    ))
    pgid, child_pid = await _wait_for_child_and_pgid(child_pid_file, tracker)
    assert os.getpgid(child_pid) == pgid
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    _assert_process_group_gone(pgid, child_pid)
    assert not tracker._active


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX 进程组测试仅适用于类 Unix 系统")
async def test_posix_orphan_descendant_reaped_by_tracker_terminate_all(tmp_path: Path) -> None:
    """父进程提前退出但后台后代逃逸时，ProcessTracker 保留登记并在 terminate_all 中回收。"""
    tracker = ProcessTracker()
    shell = AsyncLocalShellBackend(root_dir=tmp_path, timeout=5, inherit_env=True, process_tracker=tracker)
    child_pid_file = tmp_path / "child_orphan.pid"
    result = await shell.aexecute(
        "sh -c 'sleep 30 </dev/null >/dev/null 2>&1 & echo $! > child_orphan.pid'", timeout=5,
    )
    assert result.exit_code == 0
    child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
    assert len(tracker._active) == 1
    pgid = next(iter(tracker._active)).pid
    assert os.getpgid(child_pid) == pgid
    await tracker.terminate_all()
    _assert_process_group_gone(pgid, child_pid)
    assert not tracker._active


async def test_shell_precheck_blocks_hostile_commands_and_allows_workspace_commands(tmp_path: Path) -> None:
    """极简预检拦截高危/越界命令，工作区内正常命令与只读技能读取放行。"""
    ws = tmp_path / "chat" / "u1" / "c1"
    skills = tmp_path / "skills"
    for directory in (ws / ".temp", ws / "output", skills):
        directory.mkdir(parents=True, exist_ok=True)
    safe = (
        "python3 script.py && node app.js",
        "ffmpeg -y -i .temp/clip.mp4 output/final.mp4",
        "echo ok > /dev/null; ls -la output",
        "rm -rf .temp/cache && rm -rf attachments/a.pdf",
        "cat /etc/hosts; ls /usr/bin",
        f"cat {skills / 'guide.md'}",
        "echo 'sudo rm -rf /'",
        'grep -rn "sudo" src/',
    )
    blocked = (
        "sudo ls /root",
        "env sudo ls",
        "env -u PATH sudo ls",
        "nice -n 10 sudo ls",
        "/usr/bin/sudo ls",
        "rm -rf /",
        "rm -rf ~",
        "rm -rf ../u2",
        "rm -rf .",
        "rm -rf $HOME/data",
        "mkfs.ext4 /dev/sdb",
        "dd if=/dev/zero of=/dev/sda bs=1M",
        "echo wipe > /dev/sda",
        "shutdown -h now",
        ":(){ :|:& };:",
        "echo x > /etc/passwd",
        f"echo x > {skills / 'evil.md'}",
        f"rm -f {skills / 'guide.md'}",
    )
    for command in safe:
        assert check_shell_command(command, workspace_dir=ws, readonly_roots=(skills,)) is None, command
    for command in blocked:
        assert check_shell_command(command, workspace_dir=ws, readonly_roots=(skills,)) is not None, command


async def test_shell_environment_is_isolated_and_workspace_scoped(tmp_path: Path) -> None:
    """Shell 不泄漏宿主敏感变量，HOME 与临时目录强制指向当前工作区。"""
    principal = ChatPrincipal("u", "c", tmp_path / "workspace", tmp_path / "memory")
    skills = tmp_path / "skills"
    skills.mkdir()
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2, role="tutor")
    assert "MENTORLY_JWT_SECRET" not in backend.default._env
    assert backend.default._env["HOME"] == str(principal.workspace_dir.resolve())
    assert backend.default._env["TMPDIR"] == str((principal.workspace_dir / ".temp").resolve())
    result = await backend.aexecute(
        'printf "%s|%s|%s" "$MENTORLY_JWT_SECRET" "$HOME" "$TMPDIR"',
    )
    assert result.exit_code == 0
    assert result.output == (
        f"|{principal.workspace_dir.resolve()}|{(principal.workspace_dir / '.temp').resolve()}"
    )
