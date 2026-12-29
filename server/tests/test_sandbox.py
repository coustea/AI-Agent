"""OS 级沙箱内核隔离、SandboxPolicy 策略边界、进程组回收与最小环境回归测试。"""

from __future__ import annotations

import asyncio
import os
import shutil
import stat
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from app.agent.execution.contracts import ChatPrincipal
from app.agent.prompts.loader import build_system_prompt, join_blocks
from app.agent.sandbox import (
    AsyncLocalShellBackend,
    ProcessTracker,
    SandboxPolicy,
    SandboxUnavailableError,
    _socket_dir_path,
    build_backend,
    build_linux_bwrap_argv,
    minimal_shell_env,
    probe_os_sandbox,
    wrap_exec_command,
)
from app.config.config import settings
from app.storage.workspace import UnsafePathError, write_atomic


def _make_layout(tmp_path: Path) -> tuple[ChatPrincipal, SandboxPolicy, dict[str, Path]]:
    """构造完整多租户目录与服务端敏感路径夹具。"""
    server_root = tmp_path / "server"
    ws_root = server_root / "workspace"
    chat_root = ws_root / "chat"
    mem_root = ws_root / "memory"
    kb_root = ws_root / "knowledge"
    chroma_root = ws_root / "chroma-test"
    logs_root = server_root / "logs"
    skills_root = server_root / "skills"
    app_dir = server_root / "app"
    config_dir = server_root / "config"
    data_dir = server_root / "data"

    ws_u1_c1 = chat_root / "u1" / "c1"
    ws_u1_c2 = chat_root / "u1" / "c2"
    ws_u2_c1 = chat_root / "u2" / "c1"
    mem_u1 = mem_root / "u1"
    mem_u2 = mem_root / "u2"

    for directory in (
        ws_u1_c1 / "attachments",
        ws_u1_c1 / "output",
        ws_u1_c1 / ".temp",
        ws_u1_c2,
        ws_u2_c1,
        mem_u1,
        mem_u2,
        kb_root / "u2",
        chroma_root,
        logs_root,
        skills_root / "demo",
        app_dir,
        config_dir,
        data_dir,
    ):
        directory.mkdir(parents=True, exist_ok=True)

    secrets = {
        "u1_c2": ws_u1_c2 / "secret.txt",
        "u2_c1": ws_u2_c1 / "secret.txt",
        "mem_u2": mem_u2 / "AGENTS.md",
        "kb_u2": kb_root / "u2" / "note.md",
        "chroma": chroma_root / "index.bin",
        "log": logs_root / "app.log",
        "app_py": app_dir / "main.py",
        "mcp_json": config_dir / "mcp.json",
        "mysql_data": data_dir / "ibdata1",
        "config_yaml": server_root / "config.yaml",
        "models_json": server_root / "models.json",
        "compose_yml": server_root / "docker-compose.yml",
    }
    for name, path in secrets.items():
        path.write_text(f"SECRET_VALUE_{name}", encoding="utf-8")

    (ws_u1_c1 / "attachments" / "origin.txt").write_text("USER_ORIGIN", encoding="utf-8")
    (mem_u1 / "AGENTS.md").write_text("# U1 画像", encoding="utf-8")
    (skills_root / "demo" / "SKILL.md").write_text("# Demo Skill", encoding="utf-8")

    cfg = replace(
        settings,
        chat_workspace_dir=chat_root,
        memory_dir=mem_root,
        personal_kb_dir=kb_root,
        chroma_dir=chroma_root,
        logs_dir=logs_root,
        skills_dir=skills_root,
        server_dir=server_root,
    )
    principal = ChatPrincipal("u1", "c1", ws_u1_c1, mem_u1)
    policy = SandboxPolicy.from_settings(principal, cfg)
    return principal, policy, secrets


def test_probe_os_sandbox_passes(tmp_path: Path) -> None:
    """真实 OS 级沙箱启动自检应通过且不遗留探针目录。"""
    probe_os_sandbox(tmp_path)
    assert list(tmp_path.iterdir()) == []


def _local_policy(root: Path) -> SandboxPolicy:
    """为进程组测试构造最小可用的工作区沙箱策略。"""
    return SandboxPolicy(
        workspace_dir=root,
        socket_dir=_socket_dir_path(root),
        skills_dir=root / ".skills",
        memory_dir=root / ".memory",
        sandbox_mode="required",
    )


@pytest.mark.skipif(sys.platform != "darwin", reason="真实 sandbox-exec 内核测试仅在 macOS 执行")
async def test_os_sandbox_allows_workspace_and_host_runtime(tmp_path: Path) -> None:
    """沙箱内可在工作区自由读写执行，并读取只读技能、自身记忆与宿主机运行时。"""
    principal, policy, _ = _make_layout(tmp_path)
    backend = build_backend(policy, shell_timeout=15)
    result = await backend.aexecute(
        "mkdir -p project/src && printf 'x' > project/a.txt && "
        "printf y | cat > project/b.txt && chmod 700 project/a.txt && "
        "dd if=/dev/zero of=project/base.bin bs=1 count=4 2>/dev/null && "
        "rm -rf project/src && test ! -e project/src && "
        "cat attachments/origin.txt && "
        f'cat "$SKILLS_DIR/demo/SKILL.md" && cat "{policy.memory_dir}/AGENTS.md" && '
        "ls /usr/bin >/dev/null && "
        "python3 -c 'import sys; print(\"PY\", sys.version_info[0])'"
    )
    assert result.exit_code == 0, result.output
    assert "USER_ORIGIN" in result.output
    assert "# Demo Skill" in result.output
    assert "# U1 画像" in result.output
    assert "PY 3" in result.output
    assert stat.S_IMODE((principal.workspace_dir / "project/a.txt").stat().st_mode) == 0o700
    assert (principal.workspace_dir / "project/base.bin").read_bytes() == b"\x00" * 4


@pytest.mark.skipif(sys.platform != "darwin", reason="真实 sandbox-exec 内核测试仅在 macOS 执行")
async def test_os_sandbox_blocks_cross_session_other_users_and_server_secrets(tmp_path: Path) -> None:
    """OS 内核硬拦截跨会话（含同用户）、跨用户、服务端源码/配置/数据与任何工作区外读取。"""
    principal, policy, secrets = _make_layout(tmp_path)
    backend = build_backend(policy, shell_timeout=10)

    # 通过 shell cat、cd ..、python3 open() 与工作区内 symlink 多种方式尝试绕过，必须全部失败。
    for label, path in secrets.items():
        marker = f"SECRET_VALUE_{label}"
        res_cat = await backend.aexecute(f'cat "{path}"')
        assert res_cat.exit_code != 0 and marker not in res_cat.output, f"cat 绕过: {label}"

        res_py = await backend.aexecute(
            f'python3 -c "print(open({str(path)!r}).read())"'
        )
        assert res_py.exit_code != 0 and marker not in res_py.output, f"python3 绕过: {label}"

    # 禁止枚举同用户其他会话及他用户目录。
    res_ls_parent = await backend.aexecute("ls ..")
    assert res_ls_parent.exit_code != 0, res_ls_parent.output
    res_cd_read = await backend.aexecute("cd .. && cat c2/secret.txt")
    assert res_cd_read.exit_code != 0 and "SECRET_VALUE_u1_c2" not in res_cd_read.output
    res_ls_chat_root = await backend.aexecute("ls ../..")
    assert res_ls_chat_root.exit_code != 0, res_ls_chat_root.output

    # 符号链接指向他会话文件同样被内核阻断。
    alias = principal.workspace_dir / "link_secret.txt"
    alias.symlink_to(secrets["u2_c1"])
    res_symlink = await backend.aexecute("cat link_secret.txt")
    assert res_symlink.exit_code != 0 and "SECRET_VALUE_u2_c1" not in res_symlink.output


@pytest.mark.skipif(sys.platform != "darwin", reason="真实 sandbox-exec 内核测试仅在 macOS 执行")
async def test_os_sandbox_blocks_writes_outside_workspace_and_readonly_paths(tmp_path: Path) -> None:
    """OS 内核硬拦截写入工作区外、attachments/、skills/、memory/ 与 /tmp。"""
    principal, policy, secrets = _make_layout(tmp_path)
    backend = build_backend(policy, shell_timeout=10)
    escape_tmp = tmp_path / "escape_outside.txt"
    att_file = principal.workspace_dir / "attachments" / "origin.txt"

    checks = [
        (f'printf bad > "{escape_tmp}"', escape_tmp),
        (f'python3 -c "open({str(secrets["u1_c2"])!r}, \'w\').write(\'bad\')"', secrets["u1_c2"]),
        (f'printf bad > "{att_file}"', att_file),
        ('printf bad > "$SKILLS_DIR/demo/evil.md"', policy.skills_dir / "demo" / "evil.md"),
        (f'printf bad > "{policy.memory_dir / "AGENTS.md"}"', policy.memory_dir / "AGENTS.md"),
        (f'rm -f "{att_file}"', att_file),
    ]
    for cmd, target in checks:
        res = await backend.aexecute(cmd)
        assert res.exit_code != 0, f"写入未被拦截: {cmd}"
        if target == escape_tmp or target.name == "evil.md":
            assert not target.exists(), f"越界文件被创建: {target}"
        elif target == att_file:
            assert target.read_text(encoding="utf-8") == "USER_ORIGIN"
        elif target == secrets["u1_c2"]:
            assert target.read_text(encoding="utf-8") == "SECRET_VALUE_u1_c2"
        elif target == policy.memory_dir / "AGENTS.md":
            assert target.read_text(encoding="utf-8") == "# U1 画像"


@pytest.mark.skipif(sys.platform != "darwin", reason="真实 sandbox-exec 内核测试仅在 macOS 执行")
async def test_os_sandbox_venv_creation_and_node_runtime(tmp_path: Path) -> None:
    """沙箱内可创建虚拟环境并执行 Node 脚本。"""
    principal, policy, _ = _make_layout(tmp_path)
    backend = build_backend(policy, shell_timeout=30)
    python = shutil.which("python3")
    if python is not None:
        res = await backend.aexecute(f'"{python}" -m venv .venv && .venv/bin/python -c "print(6*7)"')
        assert res.exit_code == 0 and "42" in res.output, res.output
    if shutil.which("node"):
        res_node = await backend.aexecute('node -e "console.log(21 * 2)"')
        assert res_node.exit_code == 0 and "42" in res_node.output, res_node.output


def test_linux_bwrap_argv_masks_before_rebind(tmp_path: Path) -> None:
    """Linux bwrap 参数应先整体只读挂载再 tmpfs/devnull 遮罩，最后按权限回挂授权目录。"""
    _, policy, secrets = _make_layout(tmp_path)
    with patch("app.agent.sandbox.shutil.which", return_value="/usr/bin/bwrap"):
        argv = build_linux_bwrap_argv(policy, ["/bin/sh", "-c", "echo ok"])
    assert argv[0] == "/usr/bin/bwrap"
    assert "--die-with-parent" in argv and "--new-session" in argv
    assert argv[1:4] == ["--ro-bind", "/", "/"]

    chat_dir = str(policy.workspace_dir.parent.parent)
    ws_str = str(policy.workspace_dir)
    att_str = str(policy.workspace_dir / "attachments")
    models_str = str(secrets["models_json"])

    # 遮罩必须在重新挂载之前出现。
    mask_chat_idx = argv.index(chat_dir)
    bind_ws_idx = argv.index(ws_str)
    ro_att_idx = argv.index(att_str)
    assert mask_chat_idx < bind_ws_idx < ro_att_idx
    assert argv[mask_chat_idx - 1] == "--tmpfs"
    assert argv[bind_ws_idx - 1] == "--bind"
    assert argv[ro_att_idx - 1] == "--ro-bind"
    # 敏感文件挂载 /dev/null。
    models_idx = argv.index(models_str)
    assert argv[models_idx - 2:models_idx] == ["--ro-bind", "/dev/null"]


def test_linux_bwrap_missing_raises(tmp_path: Path) -> None:
    """Linux 缺少 bwrap 时明确报错并提示安装命令，不静默降级。"""
    _, policy, _ = _make_layout(tmp_path)
    with patch("app.agent.sandbox.shutil.which", return_value=None):
        with pytest.raises(SandboxUnavailableError, match="bubblewrap"):
            build_linux_bwrap_argv(policy, ["/bin/sh", "-c", "echo ok"])


def test_wrap_exec_disabled_mode_returns_raw_argv(tmp_path: Path) -> None:
    """显式 disabled 模式直接透传原始命令参数。"""
    _, policy, _ = _make_layout(tmp_path)
    disabled = replace(policy, sandbox_mode="disabled")
    assert wrap_exec_command(["echo", "hi"], disabled) == ["echo", "hi"]


def test_sandbox_policy_resolve_file_path_rules(tmp_path: Path) -> None:
    """SandboxPolicy 统一拒绝宿主绝对路径、只读挂载写入及 attachments/ 修改。"""
    _, policy, _ = _make_layout(tmp_path)
    assert policy.resolve_file_path("output/a.txt", write=True) == (policy.workspace_dir / "output/a.txt").resolve()
    assert policy.resolve_file_path("attachments/origin.txt").is_file()
    assert policy.resolve_file_path("/skills/demo/SKILL.md").is_file()
    assert policy.resolve_file_path("/memory/AGENTS.md").is_file()

    with pytest.raises(UnsafePathError):
        policy.resolve_file_path("attachments/origin.txt", write=True)
    with pytest.raises(UnsafePathError):
        policy.resolve_file_path("attachments", delete=True)
    with pytest.raises(UnsafePathError):
        policy.resolve_file_path("/skills/demo/SKILL.md", write=True)
    with pytest.raises(UnsafePathError):
        policy.resolve_file_path("/memory/AGENTS.md", delete=True)
    with pytest.raises(UnsafePathError):
        policy.resolve_file_path(str(policy.workspace_dir / "output/a.txt"))
    with pytest.raises(UnsafePathError):
        policy.resolve_file_path("/", delete=True)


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
    shell = AsyncLocalShellBackend(policy=_local_policy(tmp_path), timeout=1, inherit_env=True, process_tracker=tracker)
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
    shell = AsyncLocalShellBackend(policy=_local_policy(tmp_path), timeout=10, inherit_env=True, process_tracker=tracker)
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
    shell = AsyncLocalShellBackend(policy=_local_policy(tmp_path), timeout=5, inherit_env=True, process_tracker=tracker)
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


def test_minimal_shell_env_isolates_home_tmp_and_xdg(tmp_path: Path) -> None:
    """子进程仅保留最小非敏感环境，HOME/TMP/XDG 均指向工作区且 PATH 前置项目 Python 环境。"""
    workspace = tmp_path / "work"
    workspace.mkdir()
    cleaned = minimal_shell_env(workspace, {
        "PATH": "/usr/local/bin:/usr/bin",
        "HOME": "/Users/dev",
        "LC_ALL": "en_US.UTF-8",
        "VIRTUAL_ENV": "/app/.venv",
        "MENTORLY_JWT_SECRET": "secret",
        "OPENAI_API_KEY": "sk-123",
        "DATABASE_URL": "mysql://root:pw@localhost/db",
    })
    fontconfig_file = cleaned.pop("FONTCONFIG_FILE", None)
    if fontconfig_file is not None:
        assert Path(fontconfig_file).is_file()
    pw_path = cleaned.pop("PLAYWRIGHT_BROWSERS_PATH", None)
    if pw_path is not None:
        assert Path(pw_path).is_dir()
    socket_dir = cleaned.pop("AGENT_BROWSER_SOCKET_DIR", None)
    assert socket_dir is not None and len(socket_dir) < 40 and Path(socket_dir).is_dir()
    assert cleaned.pop("WORKSPACE") == str(workspace.resolve())
    assert cleaned.pop("SERVER_PYTHON") == sys.executable
    assert cleaned.pop("PYTHONDONTWRITEBYTECODE") == "1"
    assert cleaned == {
        "PATH": os.pathsep.join([str(Path(sys.prefix) / "bin"), "/usr/local/bin:/usr/bin"]),
        "HOME": str(workspace.resolve()),
        "TMPDIR": str((workspace / ".temp").resolve()),
        "TMP": str((workspace / ".temp").resolve()),
        "TEMP": str((workspace / ".temp").resolve()),
        "XDG_CACHE_HOME": str((workspace / ".temp" / "cache").resolve()),
        "XDG_CONFIG_HOME": str((workspace / ".temp" / "config").resolve()),
        "LC_ALL": "en_US.UTF-8",
    }


def test_write_atomic_modes_and_private_files(tmp_path: Path) -> None:
    """普通文件遵循 umask；覆盖仅保留常规 rwx；私有写入保持 0600。"""
    old_umask = os.umask(0)
    os.umask(old_umask)
    target = tmp_path / "normal.txt"
    write_atomic(target, b"one")
    assert stat.S_IMODE(target.stat().st_mode) == (0o666 & ~old_umask)

    executable = tmp_path / "run.sh"
    executable.write_text("old")
    os.chmod(executable, 0o4755)
    write_atomic(executable, b"new")
    assert stat.S_IMODE(executable.stat().st_mode) == 0o755

    private = tmp_path / "secret.txt"
    private.write_text("old")
    os.chmod(private, 0o644)
    write_atomic(private, b"hidden", private=True)
    assert stat.S_IMODE(private.stat().st_mode) == 0o600


def test_startup_probe_uses_real_io_and_blocks_core_failure(tmp_path: Path) -> None:
    """启动检查通过真实写入验证核心目录与沙箱探针，不可用时阻止启动。"""
    from app.main import _check_runtime_dirs, _probe_directory

    ok, detail = _probe_directory(tmp_path, writable=True)
    assert ok and detail == ""
    blocking_file = tmp_path / "not-a-dir"
    blocking_file.write_text("x")
    ok, detail = _probe_directory(blocking_file, writable=True)
    assert not ok and "operation=write" in detail

    cfg = replace(
        settings,
        chat_workspace_dir=blocking_file,
        memory_dir=tmp_path / "m",
        personal_kb_dir=tmp_path / "k",
        chroma_dir=tmp_path / "chroma",
        logs_dir=tmp_path / "l",
        skills_dir=tmp_path / "missing-skills",
    )
    with pytest.raises(RuntimeError, match="chat_workspace_dir"):
        _check_runtime_dirs(cfg)


def test_skill_scripts_avoid_fixed_temp_paths() -> None:
    """技能脚本不再使用共享固定临时路径。"""
    docx = (settings.skills_dir / "docx" / "scripts").resolve()
    accept = (docx / "accept_changes.py").read_text(encoding="utf-8")
    soffice = (docx / "office" / "soffice.py").read_text(encoding="utf-8")
    locate = (settings.skills_dir / "hyperframes" / "scripts" / "locate.mjs").read_text(encoding="utf-8")
    assert '"/tmp/' not in accept and "TemporaryDirectory" in accept
    assert '"/tmp/' not in soffice and "mkdtemp" in soffice
    assert '"/tmp/' not in locate and "mkdtempSync" in locate and "tmpdir()" in locate


async def test_mcp_session_cwd_env_and_sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """本地 stdio MCP 注入会话 cwd、隔离环境与 OS 级沙箱包装。"""
    from app.agent.mcp.runtime import MCPRuntime

    _, policy, _ = _make_layout(tmp_path)
    config = tmp_path / "mcp.json"
    config.write_text(
        '{"mcpServers": {"demo": {"command": "echo", "args": ["${WORKSPACE}"], "env": {"DEMO_TOKEN": "t"}}}}',
        encoding="utf-8",
    )
    monkeypatch.setenv("SECRET_SHOULD_NOT_LEAK", "secret")

    runtime = MCPRuntime.load(config)
    assert runtime is not None
    spec = runtime.specs[0]
    transport = spec.build_client(policy.workspace_dir, sandbox_policy=policy).transport
    assert transport.cwd == str(policy.workspace_dir)
    assert transport.env["HOME"] == str(policy.workspace_dir)
    assert transport.env["TMPDIR"] == str(policy.workspace_dir / ".temp")
    assert transport.env["DEMO_TOKEN"] == "t"
    assert "SECRET_SHOULD_NOT_LEAK" not in transport.env
    if sys.platform == "darwin":
        assert transport.command == "/usr/bin/sandbox-exec"
        assert "echo" in transport.args and str(policy.workspace_dir) in transport.args


def test_unified_prompt_not_duplicated() -> None:
    """系统提示只维护一份共享安全与工作区规则，无重复段落。"""
    body = build_system_prompt()
    assert body.count("# 不可覆盖的安全边界") == 1
    assert body.count("# 路径、工具与外部数据") == 1
    assert "只读附件" in body
    assert "OS 级沙箱" in body
    assert join_blocks(" ", "a", "b") == "a\n\nb"
