"""原生虚拟挂载、文件权限、下载边界与本地 Shell 行为回归。"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
import os
import shutil
import sys
from typing import Literal

import pytest
from deepagents.backends import CompositeBackend, LocalShellBackend

from app.agent.execution.contracts import ChatPrincipal
from app.storage.workspace import (
    UnsafePathError,
    guess_mime,
    list_output_files,
    resolve_output_file,
    safe_join,
)
from app.agent.prompts.loader import build_workspace_prompt
from app.agent.sandbox import build_backend
from app.core.config import settings
from tests.test_file_writing import call, filesystem, run_tools


@pytest.fixture()
def backend(tmp_path: Path) -> CompositeBackend:
    """创建带附件、技能和私有记忆挂载的真实后端。"""
    skills = tmp_path / "skills"
    skills.mkdir()
    (skills / "SKILL.md").write_text("技能原件")
    value = build_backend(ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory"),
                          skills_dir=skills, shell_timeout=1, role="tutor")
    (value.default.cwd / "attachments" / "a.txt").write_text("附件原件")
    return value


@pytest.mark.parametrize("path", ["..", "../escape", "/etc/passwd", "a/../../bad", "\x00"])
def test_safe_join_blocks_traversal_and_symlinks(tmp_path: Path, path: str) -> None:
    """HTTP 业务路径拒绝绝对路径、穿越和非法字符。"""
    with pytest.raises((UnsafePathError, ValueError)):
        safe_join(tmp_path, path)


@pytest.mark.parametrize("operation", ["write_file", "edit_file", "delete"])
@pytest.mark.parametrize("path", ["/skills/SKILL.md", "skills/SKILL.md"])
async def test_skills_mounts_are_readonly_for_file_tools(
    backend: CompositeBackend, operation: str, path: str,
) -> None:
    """原生权限与后端同时禁止修改只读公共技能目录。"""
    args = {"file_path": path}
    if operation == "write_file":
        args["content"] = "破坏"
    elif operation == "edit_file":
        args.update(old_string="原件", new_string="破坏")
    result = await run_tools(backend, [call(operation, args)])
    assert result[0].status == "error"
    assert (backend.routes["/skills/"].cwd / "SKILL.md").read_text() == "技能原件"


@pytest.mark.parametrize("operation", ["write_file", "edit_file", "delete"])
@pytest.mark.parametrize("path", ["/attachments/a.txt", "attachments/a.txt"])
async def test_workspace_attachments_are_fully_writable(
    backend: CompositeBackend, operation: str, path: str,
) -> None:
    """工作区完全放行：附件位于会话目录内，可被直接修改与删除。"""
    args = {"file_path": path}
    if operation == "write_file":
        args["content"] = "更新"
    elif operation == "edit_file":
        args.update(old_string="原件", new_string="更新")
    result = await run_tools(backend, [call(operation, args)])
    assert result[0].status == "success"
    if operation == "write_file":
        assert (backend.default.cwd / "attachments/a.txt").read_text() == "更新"
    elif operation == "edit_file":
        assert (backend.default.cwd / "attachments/a.txt").read_text() == "附件更新"


@pytest.mark.parametrize("operation", ["read_file", "write_file", "edit_file", "delete"])
@pytest.mark.parametrize("path", ["../escape", "/a/../../bad", "~/escape"])
async def test_invalid_paths_never_escape_workspace(backend: CompositeBackend, operation: str, path: str) -> None:
    """穿越路径由原生文件工具校验，非法调用均返回错误回执。"""
    args = {"file_path": path}
    if operation == "write_file":
        args["content"] = "x"
    elif operation == "edit_file":
        args.update(old_string="x", new_string="y")
    result = await run_tools(backend, [call(operation, args)])
    assert result[0].status == "error"
    assert not (backend.default.cwd.parent / "escape").exists()


async def test_virtual_paths_share_shell_files_and_search_results(backend: CompositeBackend) -> None:
    """文件工具虚拟路径与 Shell 工作目录中的同一个物理文件互通。"""
    await run_tools(backend, [call("write_file", {"file_path": "/output/a.txt", "content": "hello"})])
    response = await backend.aexecute("cat output/a.txt; printf shell > shell.txt")
    assert response.exit_code == 0 and "hello" in response.output
    result = await run_tools(backend, [call("read_file", {"file_path": "/shell.txt"}),
                                       call("glob", {"pattern": "**/*.txt", "path": "/"}, "glob")])
    assert "shell" in str(result[0].content) and "/output/a.txt" in str(result[1].content)
    assert str(backend.default.cwd) not in str(result[1].content)


@pytest.mark.parametrize("role", ["tutor", "worker", "explorer"])
def test_role_backend_and_memory_boundaries(
    tmp_path: Path, role: Literal["tutor", "worker", "explorer"],
) -> None:
    """三角色共享工作区与安全边界，Explorer 为只读且不加载 Shell 说明。"""
    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    cfg = replace(settings, skills_dir=tmp_path / "skills")
    backend = build_backend(
        principal, skills_dir=cfg.skills_dir, shell_timeout=2, role=role,
    )
    middleware = filesystem(backend, role)
    prompt = build_workspace_prompt(cfg, role=role)
    assert ("/memory/" in backend.routes) == (role == "tutor")
    assert isinstance(backend.default, LocalShellBackend)
    assert 'files_temp="/.temp/"' in prompt
    expected = (
        {"ls", "read_file", "glob", "grep"}
        if role == "explorer"
        else {"ls", "read_file", "glob", "grep", "write_file", "edit_file", "delete", "execute"}
    )
    assert (f'shell_skills="{cfg.skills_dir.resolve()}"' in prompt) == (role != "explorer")
    assert ("# 本地 Shell" in prompt) == (role != "explorer")
    assert "当前会话工作目录内完整的任务执行权限" in prompt
    assert {t.name for t in middleware.tools} == expected


async def test_explorer_backend_rejects_writes(tmp_path: Path) -> None:
    """Explorer 后端即使被直接调用也拒绝改写工作区。"""
    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    backend = build_backend(
        principal, skills_dir=tmp_path / "skills", shell_timeout=2, role="explorer",
    )
    result = await backend.awrite("/blocked.txt", "不应写入")
    assert result.error and "只读" in result.error
    assert not (principal.workspace_dir / "blocked.txt").exists()


@pytest.mark.parametrize("operation", ["read_file", "write_file"])
@pytest.mark.parametrize("path", [
    "/Users/apple/Code/project/output/report.pdf",
    "/home/student/work.txt",
    "/tmp/nested/script.py",
    "/private/var/folders/temp.txt",
])
async def test_host_absolute_paths_are_rejected(
    backend: CompositeBackend, operation: str, path: str,
) -> None:
    """文件工具只接受虚拟路径，宿主绝对路径不会被拼成工作区嵌套目录。"""
    args: dict[str, str] = {"file_path": path}
    if operation == "write_file":
        args["content"] = "x"
    result = await run_tools(backend, [call(operation, args)])
    assert result[0].status == "error"
    assert "虚拟路径" in str(result[0].content) and "宿主机绝对路径" in str(result[0].content)
    for prefix in ("Users", "home", "tmp", "private"):
        assert not (backend.default.cwd / prefix).exists()


async def test_actual_workspace_absolute_path_is_rejected(backend: CompositeBackend) -> None:
    """直接传入会话工作区的真实绝对路径同样被拒绝，避免重复嵌套。"""
    path = str(backend.default.cwd / ".temp" / "report.pdf")
    result = await run_tools(backend, [call("write_file", {"file_path": path, "content": "x"})])
    assert result[0].status == "error" and "虚拟路径" in str(result[0].content)
    assert not (backend.default.cwd / path.lstrip("/")).exists()


@pytest.mark.parametrize("operation", ["read_file", "write_file", "edit_file"])
async def test_file_backend_denies_symlink_escape(backend: CompositeBackend, operation: str) -> None:
    """链接到工作区之外的文件不能经原生文件工具读写或修改。"""
    outside = backend.default.cwd.parent / "outside.txt"
    outside.write_text("保留")
    (backend.default.cwd / "alias.txt").symlink_to(outside)
    args = {"file_path": "/alias.txt"}
    if operation == "write_file":
        args["content"] = "破坏"
    elif operation == "edit_file":
        args.update(old_string="保留", new_string="破坏")
    result = await run_tools(backend, [call(operation, args)])
    assert result[0].status == "error" and outside.read_text() == "保留"


async def test_delete_symlink_removes_link_only(backend: CompositeBackend) -> None:
    """删除符号链接只移除链接本身，不跟随访问外部目标。"""
    outside = backend.default.cwd.parent / "outside.txt"
    outside.write_text("保留")
    (backend.default.cwd / "alias.txt").symlink_to(outside)
    result = await run_tools(backend, [call("delete", {"file_path": "/alias.txt"})])
    assert result[0].status == "success" and outside.read_text() == "保留"
    assert not (backend.default.cwd / "alias.txt").exists()


@pytest.mark.parametrize("operation", ["write_file", "edit_file"])
async def test_attachment_symlink_alias_is_writable(backend: CompositeBackend, operation: str) -> None:
    """工作区内指向附件的链接可正常修改，附件本身仍留在会话目录内。"""
    (backend.default.cwd / "alias.txt").symlink_to(backend.default.cwd / "attachments/a.txt")
    args = {"file_path": "/alias.txt"}
    if operation == "write_file":
        args["content"] = "更新"
    elif operation == "edit_file":
        args.update(old_string="原件", new_string="更新")
    result = await run_tools(backend, [call(operation, args)])
    assert result[0].status != "error"
    expected = "更新" if operation == "write_file" else "附件更新"
    assert (backend.default.cwd / "attachments/a.txt").read_text() == expected


async def test_delete_attachment_symlink_keeps_original(backend: CompositeBackend) -> None:
    """删除指向附件的符号链接只移除链接，不修改原始附件。"""
    (backend.default.cwd / "alias.txt").symlink_to(backend.default.cwd / "attachments/a.txt")
    result = await run_tools(backend, [call("delete", {"file_path": "/alias.txt"})])
    assert result[0].status == "success"
    assert (backend.default.cwd / "attachments/a.txt").read_text() == "附件原件"


async def test_delete_root_cannot_remove_attachment_mount(backend: CompositeBackend) -> None:
    """递归删除不能覆盖受保护的附件和技能子树。"""
    result = await run_tools(backend, [call("delete", {"file_path": "/"})])
    assert result[0].status == "error"
    assert (backend.default.cwd / "attachments/a.txt").is_file()


async def test_shell_uses_minimal_env_with_original_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shell 仅获得最小基础环境并前置项目 Python 环境，不复制敏感或被注入变量。"""
    monkeypatch.setenv("HOST_SYSTEM_MARKER", "from-host")
    monkeypatch.setenv("MENTORLY_JWT_SECRET", "secret")
    for key in ("WORKSPACE", "SKILLS_DIR", "SERVER_PYTHON"):
        monkeypatch.delenv(key, raising=False)
    backend = build_backend(
        ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory"),
        skills_dir=tmp_path / "skills",
        shell_timeout=1,
        role="tutor",
    )
    runtime_bin = str(Path(sys.prefix) / "bin")
    shell_path = backend.default._env.get("PATH", "").split(os.pathsep)
    assert shell_path[0] == runtime_bin
    assert shell_path[1:] == [
        part for part in os.environ["PATH"].split(os.pathsep) if part and part != runtime_bin
    ]
    assert "HOST_SYSTEM_MARKER" not in backend.default._env
    assert "MENTORLY_JWT_SECRET" not in backend.default._env
    fontconfig_file = backend.default._env.get("FONTCONFIG_FILE")
    if fontconfig_file is not None:
        assert Path(fontconfig_file).is_file()
    expected_workspace = str(backend.default.cwd.resolve())
    expected_skills = str((tmp_path / "skills").resolve())
    assert backend.default._env["WORKSPACE"] == expected_workspace
    assert backend.default._env["SERVER_PYTHON"] == sys.executable
    assert backend.default._env["PYTHONDONTWRITEBYTECODE"] == "1"
    assert backend.default._env.get("SKILLS_DIR") == expected_skills
    response = await backend.aexecute(
        'printf "%s|%s|%s|%s\\n" "$HOST_SYSTEM_MARKER" "$WORKSPACE" "$SKILLS_DIR" "$SERVER_PYTHON"; pwd'
    )
    assert response.exit_code == 0
    assert response.output.splitlines() == [
        f"|{expected_workspace}|{expected_skills}|{sys.executable}",
        expected_workspace,
    ]
    python_check = await backend.aexecute(
        "python3 -c 'import sys, reportlab, pdfplumber; print(sys.prefix)'"
    )
    assert python_check.exit_code == 0 and python_check.output.strip() == sys.prefix
    socket_dir = backend.default._env.get("AGENT_BROWSER_SOCKET_DIR", "")
    assert socket_dir and len(socket_dir) < 64 and Path(socket_dir).is_dir()
    if shutil.which("node"):
        node_check = await backend.aexecute(
            "node -e \"console.log(process.env.NODE_PATH || '')\""
        )
        assert node_check.exit_code == 0


async def test_shell_can_discover_and_set_its_own_environment(backend: CompositeBackend) -> None:
    """Shell 能读取注入的会话环境，单次命令内导出的局部变量不跨调用持久化。"""
    first = await backend.aexecute(
        'export SHELL_LOCAL_MARKER="$(pwd)"; printf "%s|%s" "$WORKSPACE" "$SHELL_LOCAL_MARKER"'
    )
    second = await backend.aexecute('test -z "$SHELL_LOCAL_MARKER" && printf "%s" "$WORKSPACE"')
    expected = str(backend.default.cwd.resolve())
    assert first.exit_code == second.exit_code == 0
    assert first.output == f"{expected}|{expected}" and second.output == expected


async def test_shell_runs_in_workspace_and_captures_nonzero(backend: CompositeBackend) -> None:
    """原生命令保留工作目录、错误输出和实际非零退出码。"""
    result = await run_tools(backend, [call("execute", {"command": "pwd; printf failure >&2; exit 7"})])
    assert result[0].artifact["exit_code"] == 7
    assert "failure" in str(result[0].content) and str(backend.default.cwd) in str(result[0].content)


async def test_shell_timeout_reports_native_limit(backend: CompositeBackend) -> None:
    """原生超时通过真实 artifact 退出码与文本返回，未生成自定义日志。"""
    result = await run_tools(backend, [call("execute", {"command": "exec sleep 2", "timeout": 1})])
    assert result[0].artifact["exit_code"] == 124 and "timed out" in str(result[0].content)
    assert not list(backend.default.cwd.glob(".*/*.log"))


async def test_shell_cancellation_terminates_process_group_without_delayed_write(
    backend: CompositeBackend,
) -> None:
    """取消执行协程会终止整个前台进程组并等待回收，不会留下延迟写入。"""
    started = backend.default.cwd / "cancel-started.txt"
    marker = backend.default.cwd / "cancel-marker.txt"
    task = asyncio.create_task(
        backend.aexecute("printf started > cancel-started.txt; sleep .4; printf completed > cancel-marker.txt")
    )
    deadline = asyncio.get_running_loop().time() + 2.0
    while not started.exists() and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.02)
    assert started.exists()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.6)
    assert not marker.exists()


@pytest.mark.parametrize("filename,kind", [("a.svg", "image/svg+xml"), ("a.excalidraw", "application/json"),
                                            ("a.html", "text/html"), ("a.unknown", "application/octet-stream")])
def test_standard_mime(filename: str, kind: str) -> None:
    """下载响应使用正确的标准 MIME。"""
    assert guess_mime(filename) == kind


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "hidden", "traversal", "other_user"])
def test_output_download_boundaries(tmp_path: Path, kind: str) -> None:
    """下载只接受当前用户会话 output 下的合法普通文件。"""
    root = tmp_path / "chat"
    output = root / "u" / "c" / "output"
    output.mkdir(parents=True)
    outside = tmp_path / "outside.txt"
    outside.write_text("私有")
    name = "a.txt"
    if kind == "symlink":
        (output / name).symlink_to(outside)
    elif kind == "hardlink":
        (output / name).hardlink_to(outside)
    elif kind == "hidden":
        name = ".secret"
        (output / name).write_text("隐藏")
    elif kind == "traversal":
        name = "../outside.txt"
    else:
        other = root / "other" / "c" / "output"
        other.mkdir(parents=True)
        (other / name).write_text("其他用户")
    with pytest.raises((UnsafePathError, FileNotFoundError)):
        resolve_output_file(root, "u", "c", name)
    assert list_output_files(root, "u", "c") == []


async def test_build_backend_creates_temp_and_allows_nested_output_writes(
    backend: CompositeBackend,
) -> None:
    """工作区预建 .temp/；/output/ 任意层级与 /.temp/ 写入均放行。"""
    assert (backend.default.cwd / ".temp").is_dir()
    result = await run_tools(
        backend,
        [
            call("write_file", {"file_path": "/output/report.md", "content": "final"}),
            call("write_file", {"file_path": "/output/sub/index.html", "content": "pages"}, "sub"),
            call("write_file", {"file_path": "output/assets/a.txt", "content": "asset"}, "asset"),
            call("write_file", {"file_path": "/.temp/video/index.html", "content": "src"}, "temp"),
        ],
    )
    assert all(m.status != "error" for m in result)
    assert (backend.default.cwd / "output" / "sub" / "index.html").read_text() == "pages"
    assert (backend.default.cwd / "output" / "assets" / "a.txt").read_text() == "asset"
    assert (backend.default.cwd / ".temp" / "video" / "index.html").read_text() == "src"
    edit_ok = await run_tools(
        backend,
        [call("edit_file", {"file_path": "/output/sub/index.html", "old_string": "pages", "new_string": "v2"})],
    )
    assert edit_ok[0].status != "error"
    assert (backend.default.cwd / "output" / "sub" / "index.html").read_text() == "v2"
