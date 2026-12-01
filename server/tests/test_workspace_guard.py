"""会话工作目录、文件原子性与命令生命周期；不假设宿主机沙箱隔离。"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

import pytest

from app.chat.middleware.tool_guard import check_command
from app.chat.workspace import (
    ChatPrincipal,
    UnsafePathError,
    WorkspaceBackend,
    build_backend,
    clean_shell_env,
    guess_mime,
    safe_join,
)


@pytest.fixture
def backend(tmp_path: Path) -> WorkspaceBackend:
    """创建真实临时工作区和只读技能挂载。"""
    skills = tmp_path / "skills"
    skills.mkdir()
    (skills / "note.md").write_text("技能资料")
    return build_backend(
        ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory"),
        skills_dir=skills,
        shell_timeout=2,
    )


@pytest.mark.parametrize("path", ["..", "../escape", "/etc/passwd", "a/../../bad", "", "\x00"])
def test_safe_join_blocks_traversal_and_symlinks(tmp_path: Path, path: str) -> None:
    """外部下载和租户路径拒绝穿越或绝对路径。"""
    with pytest.raises(UnsafePathError):
        safe_join(tmp_path, path)


@pytest.mark.parametrize("mode", ["write", "append", "edit", "delete", "upload"])
def test_skills_is_readonly_for_file_tools(backend: WorkspaceBackend, mode: str) -> None:
    """所有文件写入口拒绝技能挂载，读取仍保留。"""
    path = str(backend.default.cwd.parent / "skills/note.md")
    assert "技能资料" in backend.download_files([path])[0].content.decode()
    if mode == "write":
        result = backend.write(path, "bad")
    elif mode == "append":
        result = backend.append(path, "bad", 0)
    elif mode == "edit":
        result = backend.edit(path, "技能", "bad")
    elif mode == "delete":
        result = backend.delete(path)
    else:
        result = backend.upload_files([(path, b"bad")])[0]
    assert result.error


@pytest.mark.parametrize("path", ["a.txt", "中文.txt", "sub/a.txt", "sub/中文.txt"])
async def test_chunked_write_preserves_bytes_and_session_boundaries(
    backend: WorkspaceBackend, path: str
) -> None:
    """真实绝对路径的分段追加不插入换行或额外目录。"""
    path = str(backend.default.cwd / path)
    assert not (await backend.awrite(path, "第一段\r\n")).error
    assert not (await backend.aappend(path, "第二段\n", len("第一段\r\n".encode()))).error
    raw = Path(path).read_bytes()
    assert raw == "第一段\r\n第二段\n".encode()
    await backend.close()


@pytest.mark.parametrize("operation", ["read", "write", "append", "edit", "delete", "upload"])
@pytest.mark.parametrize(
    "path",
    ["/workspace/chat/u/c/bs-search/probe.cjs", "../outside/probe.cjs", "/etc/passwd"],
)
def test_invalid_paths_never_create_nested_workspace(
    backend: WorkspaceBackend, operation: str, path: str
) -> None:
    """越界绝对路径与穿越相对路径均被拒绝，不能逃逸工作区。"""
    before = set(backend.default.cwd.rglob("*"))
    with pytest.raises(UnsafePathError):
        if operation == "read":
            backend.read(path)
        elif operation == "write":
            backend.write(path, "sample")
        elif operation == "append":
            backend.append(path, "sample", 0)
        elif operation == "edit":
            backend.edit(path, "old", "new")
        elif operation == "delete":
            backend.delete(path)
        else:
            backend.upload_files([(path, b"sample")])
    assert set(backend.default.cwd.rglob("*")) == before


async def test_real_paths_share_shell_files_and_search_results(backend: WorkspaceBackend) -> None:
    """文件工具和真实 Bash 双向访问同一文件，检索结果也使用实际路径。"""
    root = backend.default.cwd
    script = root / "bs-search/probe.sh"
    await backend.awrite(str(script), "printf 'REAL_PATH_OK\\n'\n")
    response = await backend.aexecute('bash "$WORKSPACE/bs-search/probe.sh"')
    assert response.exit_code == 0 and response.output.split("\nExecution:")[0] == "REAL_PATH_OK\n"
    await backend.aexecute("printf 'from-shell' > bs-search/数据.txt")
    file = str(root / "bs-search/数据.txt")
    assert backend.download_files([file])[0].content == b"from-shell"
    assert not (await backend.aappend(file, "\n追加", len(b"from-shell"))).error
    assert not (await backend.aedit(file, "from-shell", "changed")).error
    assert backend.download_files([file])[0].content == "changed\n追加".encode()
    assert file in [entry["path"] for entry in backend.ls(str(script.parent)).entries]
    assert file in [entry["path"] for entry in backend.glob("*.txt", str(script.parent)).matches]
    assert file in [entry["path"] for entry in backend.grep("changed", str(script.parent)).matches]
    uploaded = str(root / "bs-search/上传.bin")
    assert not (await backend.aupload_files([(uploaded, b"data")]))[0].error
    assert not (await backend.adelete(uploaded)).error
    assert not Path(uploaded).exists() and not (root / "workspace").exists()
    assert backend.artifacts_root == str(root)
    await backend.close()


@pytest.mark.parametrize("failure", ["directory", "file"])
async def test_log_creation_failure_does_not_register_execution(
    backend: WorkspaceBackend, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    """日志目录或文件创建失败不能留下执行占用，收尾不能等待自身。"""
    log_dir = backend.default.cwd / ".executions"
    if failure == "directory":
        log_dir.write_text("blocked")
    else:
        original_open = Path.open

        def open_log(path: Path, *args: Any, **kwargs: Any) -> Any:
            """仅模拟执行日志写入失败，其余文件仍正常访问。"""
            if path.parent == log_dir:
                raise PermissionError("log denied")
            return original_open(path, *args, **kwargs)

        monkeypatch.setattr(Path, "open", open_log)
    with pytest.raises(OSError):
        await backend.aexecute("echo should-not-run > output/unexpected.txt")
    assert not backend.default.executions
    assert not (backend.default.cwd / "output/unexpected.txt").exists()
    await asyncio.wait_for(backend.close(), timeout=1)


def test_project_config_is_outside_authorized_directories(backend: WorkspaceBackend) -> None:
    """服务配置位于工作区之外，文件工具不能读取其中的凭据。"""
    from app.config import CONFIG_FILE

    with pytest.raises(UnsafePathError):
        backend.read(str(CONFIG_FILE))


def test_real_memory_path_and_readonly_ancestors(backend: WorkspaceBackend) -> None:
    """真实个人记忆目录可写，附件祖先和旧虚拟别名不可用于绕过权限。"""
    memory = backend.default.cwd.parent / "memory/AGENTS.md"
    assert not backend.write(str(memory), "学习目标").error
    assert backend.download_files([str(memory)])[0].content == "学习目标".encode()
    for alias in ("/skills/note.md", "/memory/AGENTS.md", "/attachments/raw.md"):
        with pytest.raises(UnsafePathError):
            backend.write(alias, "changed")
    assert backend.delete(str(backend.default.cwd / "attachments")).error


def test_backend_append_requires_matching_offset_and_write_refuses_overwrite(
    backend: WorkspaceBackend,
) -> None:
    """追加必须匹配字节位置，write 不覆盖已有文件，编辑仍可精确修改。"""
    path = backend.default.cwd / "out.txt"
    assert not backend.write(str(path), "start\n").error
    size = path.stat().st_size
    assert not backend.append(str(path), "segment-0\n", size).error
    size = path.stat().st_size
    stale = backend.append(str(path), "stale\n", 0)
    assert stale.error and stale.size_bytes == size
    assert backend.write(str(path), "replacement").error
    assert backend.edit(str(path), "start", "changed").occurrences == 1
    assert path.read_text() == "changed\nsegment-0\n"


def test_atomic_create_failure_leaves_no_partial_file(
    backend: WorkspaceBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    """原子发布失败时不留下目标文件或临时文件。"""
    def fail(*args: Any, **kwargs: Any) -> None:
        """模拟文件系统链接发布失败。"""
        raise OSError("disk error")

    monkeypatch.setattr(os, "link", fail)
    with pytest.raises(OSError):
        backend.write(str(backend.default.cwd / "new.txt"), "payload")
    assert not (backend.default.cwd / "new.txt").exists()
    assert not list(backend.default.cwd.glob(".write-*"))


@pytest.mark.parametrize(
    "command,denied",
    [
        ("find / -name '*.pdf'", True),
        ("rm -rf /", True),
        ("sudo ls", True),
        ("echo sudo", False),
        ("rm -rf ./build", False),
        ("find .", False),
        ("dd if=/dev/zero of=x", True),
        ("uv add kokoro", False),
        ("uv sync", False),
        ("uv pip install numpy", False),
        ("python -m pip install numpy", False),
        ("uv venv .venv-kokoro", False),
        ("uv run --with numpy python x.py", False),
        ("uv run --isolated python x.py", False),
        ("hf download hexgrad/Kokoro-82M-v1.1-zh", False),
        ("uv run --no-sync python x.py", False),
        ("uv run --no-sync --project /srv/server python x.py", False),
        ("uv pip list", False),
        ("echo 'uv sync'", False),
    ],
)
def test_toolguard(command: str, denied: bool) -> None:
    """预检只拒绝明显危险操作，不充当完整 Shell 解析器。"""
    assert (check_command(command) is not None) == denied


def test_environment_is_explicit_whitelist(
    backend: WorkspaceBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    """未知凭据同样不会进入命令环境，不依赖密钥名称黑名单。"""
    monkeypatch.setenv("MY_UNUSUAL_CREDENTIAL", "do-not-leak")
    monkeypatch.setenv("NODE_OPTIONS", "dangerous")
    monkeypatch.setenv("TOOLCHAIN_ROOT", "/configured/toolchain")
    monkeypatch.setenv("WORKSPACE", "/not-this-session")
    env = clean_shell_env(backend.default.cwd, backend.default.cwd.parent / "skills")
    assert "MY_UNUSUAL_CREDENTIAL" not in env and "NODE_OPTIONS" not in env
    assert "TOOLCHAIN_ROOT" not in env
    assert Path(env["WORKSPACE"]) == backend.default.cwd
    assert Path(env["SERVER_DIR"]).joinpath("pyproject.toml").is_file()
    assert Path(env["SERVER_PYTHON"]).is_file()
    assert env["HOME"] == str(Path.home())
    assert not (backend.default.cwd / ".home").exists()
    env = clean_shell_env(
        backend.default.cwd, backend.default.cwd.parent / "skills",
        ("TOOLCHAIN_ROOT", "NOT_DEFINED", "WORKSPACE"),
    )
    assert env["TOOLCHAIN_ROOT"] == "/configured/toolchain" and "NOT_DEFINED" not in env
    assert "MY_UNUSUAL_CREDENTIAL" not in env and "NODE_OPTIONS" not in env
    assert Path(env["WORKSPACE"]) == backend.default.cwd


def test_environment_without_optional_host_variables(
    backend: WorkspaceBackend, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """启动进程未设置 PATH 或 HOME 时沿用操作系统默认路径和账户目录。"""
    monkeypatch.delenv("PATH", raising=False)
    monkeypatch.delenv("HOME", raising=False)
    env = clean_shell_env(backend.default.cwd, backend.default.cwd.parent / "skills")
    assert env["PATH"] == os.defpath
    assert env["HOME"] == str(Path.home())


async def test_shell_runs_in_workspace_and_captures_nonzero(backend: WorkspaceBackend) -> None:
    """命令初始目录正确，stdout 和实际非零状态均保留。"""
    response = await backend.aexecute('printf "%s" "$PWD"; exit 3')
    assert response.exit_code == 3 and response.output.split("\nExecution:")[0] == str(backend.default.cwd)
    response = await backend.aexecute('printf "ok" > out.txt; command -v bash')
    assert response.exit_code == 0 and (backend.default.cwd / "out.txt").read_text() == "ok"


async def test_shell_limits_output_during_execution(backend: WorkspaceBackend) -> None:
    """大量连续输出在读取期间截断，不先积累进内存。"""
    backend.default._max_output_bytes = 1000
    response = await backend.aexecute("yes abc | head -c 1000000")
    assert response.truncated and len(response.output.split("\nExecution:")[0]) < 1100


@pytest.mark.parametrize("cancel", [False, True])
async def test_async_shell_cancellation_and_timeout_reap_process_group(
    backend: WorkspaceBackend, cancel: bool
) -> None:
    """超时与取消都会杀死同组子进程，禁止后续延迟写文件。"""
    task = asyncio.create_task(
        backend.aexecute(
            "(sleep .4; echo escaped > escaped.txt) & wait", timeout=0.1 if not cancel else 5
        )
    )
    await asyncio.sleep(0.03)
    if cancel:
        task.cancel()
    with pytest.raises(asyncio.CancelledError if cancel else TimeoutError):
        await task
    await asyncio.sleep(0.45)
    assert not (backend.default.cwd / "escaped.txt").exists()


async def test_cancelled_file_thread_finishes_one_complete_write(
    backend: WorkspaceBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    """磁盘线程不可强杀，取消后仍由本轮 close 监管并等待完整写入。"""
    import threading

    started, release = threading.Event(), threading.Event()
    original = backend.default.write

    def slow(path: str, content: str, overwrite: bool = False) -> Any:
        """用同步屏障模拟正在运行的磁盘任务。"""
        started.set()
        release.wait(2)
        return original(path, content, overwrite)

    monkeypatch.setattr(backend.default, "write", slow)
    task = asyncio.create_task(backend.awrite(str(backend.default.cwd / "out.txt"), "完整片段"))
    await asyncio.to_thread(started.wait, 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    closing = asyncio.create_task(backend.close())
    await asyncio.sleep(0.01)
    assert not closing.done()
    release.set()
    await closing
    assert (backend.default.cwd / "out.txt").read_text() == "完整片段"


@pytest.mark.parametrize(
    "filename,kind",
    [
        ("x.pdf", "application/pdf"),
        ("x.excalidraw", "application/json"),
        ("x.unknownformat", "application/octet-stream"),
        ("x.png", "image/png"),
    ],
)
def test_standard_mime(filename: str, kind: str) -> None:
    """标准库类型识别及业务格式补充稳定。"""
    assert guess_mime(filename) == kind


async def test_close_cancels_parallel_shell_left_by_failed_sibling(
    backend: WorkspaceBackend,
) -> None:
    """框架并行任务中某个失败时，close 回收仍在运行的兄弟 Shell。"""
    task = asyncio.create_task(backend.aexecute("sleep .3; echo escaped > late.txt"))
    for _ in range(100):
        if backend.default.executions:
            break
        await asyncio.sleep(0.001)
    await backend.close()
    assert task.cancelled()
    await asyncio.sleep(0.35)
    assert not (backend.default.cwd / "late.txt").exists()


@pytest.mark.parametrize("operation", ["read", "write", "edit", "delete", "append"])
def test_file_backend_denies_symlink_escape(
    backend: WorkspaceBackend, tmp_path: Path, operation: str
) -> None:
    """静态符号链接不能让文件工具越出当前挂载根。"""
    outside = tmp_path / "outside.txt"
    outside.write_text("secret")
    (backend.default.cwd / "link.txt").symlink_to(outside)
    try:
        if operation == "read":
            result = backend.read(str(backend.default.cwd / "link.txt"))
        elif operation == "write":
            result = backend.write(str(backend.default.cwd / "link.txt"), "new")
        elif operation == "edit":
            result = backend.edit(str(backend.default.cwd / "link.txt"), "secret", "new")
        elif operation == "delete":
            result = backend.delete(str(backend.default.cwd / "link.txt"))
        else:
            result = backend.append(str(backend.default.cwd / "link.txt"), "new", 0)
        assert result.error
    except UnsafePathError:
        pass
    assert outside.read_text() == "secret"


@pytest.mark.parametrize("alias", [False, True])
@pytest.mark.parametrize("operation", ["write", "append", "edit", "delete", "upload"])
async def test_attachment_readonly_and_aliases(
    backend: WorkspaceBackend, operation: str, alias: bool
) -> None:
    """附件可读，所有异步写入口及工作区内路径别名均不能改写原件。"""
    import hashlib

    root = backend.default.cwd
    original = root / "attachments" / "original.md"
    original.write_text("original")
    before = hashlib.sha256(original.read_bytes()).hexdigest()
    if alias:
        (root / "alias").symlink_to(root / "attachments", target_is_directory=True)
    path = str(root / ("alias/original.md" if alias else "attachments/original.md"))
    assert (await backend.adownload_files([path]))[0].content == b"original"
    try:
        if operation == "write":
            result = await backend.awrite(path, "changed")
        elif operation == "append":
            result = await backend.aappend(path, "changed", 0)
        elif operation == "edit":
            result = await backend.aedit(path, "original", "changed")
        elif operation == "delete":
            result = await backend.adelete(path)
        else:
            result = (await backend.aupload_files([(path, b"changed")]))[0]
        assert result.error
    except PermissionError:
        assert alias
    assert hashlib.sha256(original.read_bytes()).hexdigest() == before
    assert not backend.default.pending
    # 普通复制生成独立副本后，工作文件允许正常编辑。
    response = await backend.aexecute("cp attachments/original.md copy.md")
    assert response.exit_code == 0
    assert not (
        await backend.aedit(str(backend.default.cwd / "copy.md"), "original", "changed")
    ).error
    assert original.read_text() == "original" and (root / "copy.md").read_text() == "changed"
    await backend.close()


def test_delete_root_cannot_remove_attachment_mount(backend: WorkspaceBackend) -> None:
    """默认后端不能通过删除挂载祖先绕过只读目录。"""
    assert backend.delete(str(backend.default.cwd)).error
    assert (backend.default.cwd / "attachments").is_dir()


async def test_shell_truncated_failure_keeps_last_error(backend: WorkspaceBackend) -> None:
    """执行期间即限制输出，同时保留末尾退出原因。"""
    backend.default._max_output_bytes = 1000
    result = await backend.aexecute(
        "printf 'START\\n'; yes listing | head -c 100000; printf '\\nMODULE_NOT_FOUND\\n' >&2; exit 7"
    )
    assert result.exit_code == 7 and result.truncated
    assert "START" in result.output and "MODULE_NOT_FOUND" in result.output
    assert len(result.output.split("\nExecution:")[0]) < 1100


def test_attachment_hardlink_cannot_be_used_as_editable_copy(backend: WorkspaceBackend) -> None:
    """硬链接仍共享原件内容，必须拒绝追加或上传，普通副本不受影响。"""
    root = backend.default.cwd
    original = root / "attachments/raw.md"
    original.write_text("original")
    (root / "linked.md").hardlink_to(original)
    with pytest.raises(PermissionError):
        backend.append(str(backend.default.cwd / "linked.md"), "changed", 0)
    assert backend.upload_files([(str(backend.default.cwd / "linked.md"), b"changed")])[0].error
    assert original.read_text() == "original"


async def test_shell_timeout_reports_limit_command_and_output(backend: WorkspaceBackend) -> None:
    """命令超时带真实时限和已排空的输出，仍保留原异常链。"""
    from app.logger import error_reason

    with pytest.raises(TimeoutError) as raised:
        await backend.aexecute("printf 'BEFORE_TIMEOUT\\n'; sleep 10", timeout=0.03)
    reason = error_reason(raised.value)
    assert "Shell 命令在 0.03 秒内未结束" in reason
    assert "实际耗时" in reason and "BEFORE_TIMEOUT" in reason
    assert raised.value.__cause__ is not None
    assert not backend.default.executions
