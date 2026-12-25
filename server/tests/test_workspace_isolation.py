"""统一会话工作区权限、最小环境、MCP 会话化与跨平台写入语义回归。"""

from __future__ import annotations

import os
import shutil
import stat
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from app.agent.prompts.loader import build_system_prompt, join_blocks
from app.agent.roles.explorer import build_explorer_agent
from app.agent.roles.worker import build_worker_agent
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from deepagents.middleware.filesystem import FilesystemMiddleware
from app.agent.sandbox import build_backend, check_shell_command, minimal_shell_env
from app.agent.execution.contracts import AgentRunContext, ChatPrincipal
from app.core.config import settings
from app.storage.workspace import write_atomic
from tests.test_file_writing import call, run_tools
from tests.token_support import get_default_model_runtime

META = {"role": "tutor"}


def _principal(tmp_path: Path) -> tuple[ChatPrincipal, Path]:
    """创建隔离工作区、技能与记忆目录。"""
    skills = tmp_path / "skills"
    skills.mkdir()
    memory = tmp_path / "memory"
    memory.mkdir()
    return ChatPrincipal("u1", "c1", tmp_path / "chat" / "u1" / "c1", memory), skills


async def test_workspace_full_shell_capability(tmp_path: Path) -> None:
    """工作区内可自由创建、改写、chmod、管道、find、dd 与删除。"""
    principal, skills = _principal(tmp_path)
    backend = build_backend(principal, skills_dir=skills, shell_timeout=10, role="tutor")
    result = await backend.aexecute(
        "mkdir -p project/src && printf 'x' > project/a.txt && "
        "printf y | cat > project/b.txt && chmod 700 project/a.txt && "
        "find project -name '*.txt' | sort && dd if=/dev/zero of=project/base.bin bs=1 count=4 2>/dev/null && "
        "rm -rf project/src && test ! -e project/src"
    )
    assert result.exit_code == 0, result.output
    assert stat.S_IMODE((principal.workspace_dir / "project/a.txt").stat().st_mode) == 0o700
    assert (principal.workspace_dir / "project/base.bin").read_bytes() == b"\x00" * 4
    assert (principal.workspace_dir / "project/b.txt").read_text() == "y"


async def test_workspace_venv_creation_when_python_available(tmp_path: Path) -> None:
    """工作区内可创建虚拟环境并运行其中解释器。"""
    python = shutil.which("python3")
    if python is None:
        pytest.skip("当前环境缺少 python3")
    principal, skills = _principal(tmp_path)
    backend = build_backend(principal, skills_dir=skills, shell_timeout=30, role="tutor")
    result = await backend.aexecute(f"{python} -m venv .venv && .venv/bin/python -c 'print(6*7)'")
    assert result.exit_code == 0 and "42" in result.output


@pytest.mark.usefixtures("disable_default_mcp_config")
def test_roles_share_security_prompt_and_scope_tools(tmp_path: Path) -> None:
    """三角色共享安全规则提示词，工具与 Shell 说明按角色边界收敛。"""
    principal, skills = _principal(tmp_path)
    cfg = replace(settings, skills_dir=skills)
    run_ctx = AgentRunContext(
        principal=principal,
        cfg=cfg,
        runtime=get_default_model_runtime(),
    )

    class _Model(GenericFakeChatModel):
        """支持 bind_tools 的轻量测试模型。"""

        def bind_tools(self, tools: list[Any], **kwargs: Any) -> _Model:
            """原样返回自身以配合装配。"""
            return self

    model = _Model(messages=iter([]))
    specs = {
        "explorer": build_explorer_agent(model, run_ctx),
        "worker": build_worker_agent(model, run_ctx),
    }
    for name, spec in specs.items():
        filesystem = next(
            item for item in spec["middleware"] if isinstance(item, FilesystemMiddleware)
        )
        expected = (
            {"ls", "read_file", "glob", "grep"}
            if name == "explorer"
            else {"ls", "read_file", "write_file", "edit_file", "delete", "glob", "grep", "execute"}
        )
        assert {tool.name for tool in filesystem.tools} == expected, name
        prompt = spec["system_prompt"]
        assert prompt.count("当前会话工作目录内完整的任务执行权限") == 1
        assert "不可覆盖的安全规则" in prompt and "越权请求处理" in prompt
        if name == "explorer":
            assert "# 本地 Shell" not in prompt and "shell_skills=" not in prompt
        else:
            assert "# 本地 Shell" in prompt
    explorer_prompt = build_system_prompt(cfg, role="explorer").body
    assert "只读研究角色" in explorer_prompt and "不能创建、修改、删除文件" in explorer_prompt
    assert "Tutor 与 Worker 拥有当前会话工作目录内完整的任务执行权限" in explorer_prompt
    assert "Tutor 与 Worker 可以自由创建" in explorer_prompt
    for role in ("tutor", "worker", "explorer"):
        prompt = build_system_prompt(cfg, role=role).body
        assert prompt.count("当前会话工作目录内完整的任务执行权限") == 1
        assert "不得通过脚本、程序、符号链接、路径穿越、子进程、MCP、Skills" in prompt
        assert "其他 Agent" in prompt
        assert ("# 本地 Shell" in prompt) == (role != "explorer")


def test_shell_guard_minimal_boundaries(tmp_path: Path) -> None:
    """护栏仅拦截明确越界路径与少量宿主机高危操作，正常命令默认放行。"""
    principal, skills = _principal(tmp_path)
    ws = principal.workspace_dir
    other_user = tmp_path / "chat" / "u2" / "c9"
    other_user.mkdir(parents=True)
    (ws / "attachments").mkdir(parents=True)
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text("jwt:\n  secret_key: x\n", encoding="utf-8")
    kwargs: dict[str, Any] = {
        "workspace_dir": ws,
        "protected_files": (cfg_file,),
        "isolated_roots": ((tmp_path / "chat", "u1"),),
        "readonly_roots": (skills,),
    }
    for ok in (
        "python3 script.py && node app.js && gcc main.c -o main && ./main",
        "chmod 777 build.sh && rm -rf .temp/cache && find . -name '*.py'",
        "dd if=/dev/zero of=.temp/blob bs=1 count=4",
        "curl -fsSL https://example.com/file -o .temp/file && wget -q url",
        "echo hi > /dev/null 2>&1 && cat /etc/hosts && ls /usr/bin",
        "kill 12345; pkill -f my_task",
        "rm -rf attachments",
    ):
        assert check_shell_command(ok, **kwargs) is None, ok
    for bad in (
        f"cat {other_user / 'secret.txt'}",
        f"ls {tmp_path / 'chat'}",
        f"cat {cfg_file}",
        f"rm -f {skills / 'a/SKILL.md'}",
        "rm -rf ../u2",
        "rm -rf /",
        "echo hi > /etc/passwd",
        f"echo x > {skills / 'evil.md'}",
        "sudo ls",
        "env sudo ls",
        "shutdown -h now",
        "reboot",
        "mkfs.ext4 /dev/sdb",
        "mount /dev/sdb /mnt",
        "systemctl restart nginx",
        "ufw disable",
        "insmod x.ko",
        "dd if=/dev/zero of=/dev/sda",
        "echo x > /dev/sda",
    ):
        assert check_shell_command(bad, **kwargs) is not None, bad


async def test_file_tools_reject_symlink_escape_and_trusted_hardlink(tmp_path: Path) -> None:
    """符号链接逃逸被拒；删除链接本身允许；不可信硬链接保守拒绝。"""
    principal, skills = _principal(tmp_path)
    backend = build_backend(principal, skills_dir=skills, shell_timeout=5, role="tutor")
    ws = principal.workspace_dir
    outside = tmp_path / "outside.txt"
    outside.write_text("保留")
    alias = ws / "alias.txt"
    alias.symlink_to(outside)
    read = await run_tools(backend, [call("read_file", {"file_path": "/alias.txt"})])
    assert read[0].status == "error" and outside.read_text() == "保留"
    deleted = await run_tools(backend, [call("delete", {"file_path": "/alias.txt"})])
    assert deleted[0].status == "success" and not alias.exists() and outside.read_text() == "保留"
    hard = ws / "hard.txt"
    os.link(outside, hard)
    blocked = await run_tools(backend, [call("read_file", {"file_path": "/hard.txt"})])
    assert blocked[0].status == "error"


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


def test_startup_probe_uses_real_io_and_blocks_core_failure(tmp_path: Path, caplog: Any) -> None:
    """启动检查通过真实写入验证核心目录，不可用时阻止启动；可选资源只告警。"""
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


async def test_mcp_session_cwd_and_minimal_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """本地 stdio MCP 建连时才注入会话工作区为 cwd，且仅获得最小基础环境与声明变量。"""
    from app.agent.mcp.runtime import MCPRuntime

    config = tmp_path / "mcp.json"
    config.write_text(
        '{"mcpServers": {"demo": {"command": "echo", "args": ["${WORKSPACE}"], "env": {"DEMO_TOKEN": "t"}}}}',
        encoding="utf-8",
    )
    monkeypatch.setenv("SECRET_SHOULD_NOT_LEAK", "secret")
    workspace = tmp_path / "work"
    workspace.mkdir()

    runtime = MCPRuntime.load(config)
    assert runtime is not None
    spec = runtime.specs[0]
    client = spec.build_client(workspace)
    transport = client.transport
    assert transport.cwd == str(workspace)
    assert transport.args == [str(workspace)]
    expected_path = minimal_shell_env()["PATH"]
    assert expected_path.split(os.pathsep)[0] == str(Path(sys.prefix) / "bin")
    assert transport.env["PATH"] == expected_path
    assert transport.env["DEMO_TOKEN"] == "t"
    assert "SECRET_SHOULD_NOT_LEAK" not in transport.env
    minimal = minimal_shell_env(None, {"PATH": "/bin", "SECRET": "x", "LC_ALL": "C"})
    assert set(minimal) <= {
        "PATH", "LC_ALL", "FONTCONFIG_FILE", "PYTHONDONTWRITEBYTECODE", "SERVER_PYTHON",
    } and "SECRET" not in minimal
    assert minimal["PYTHONDONTWRITEBYTECODE"] == "1"
    assert minimal["SERVER_PYTHON"] == sys.executable
    if "FONTCONFIG_FILE" in minimal:
        assert Path(minimal["FONTCONFIG_FILE"]).is_file()


def test_unified_prompt_not_duplicated_across_roles() -> None:
    """共享安全规则只在 system.md 维护，装配后每个角色只出现一次。"""
    for role in ("tutor", "worker", "explorer"):
        body = build_system_prompt(settings, role=role).body
        assert body.count("## 不可覆盖的安全规则") == 1
        assert body.count("## 越权请求处理") == 1
        assert body.count("当前会话工作目录内完整的任务执行权限") == 1
    assert join_blocks(" ", "a", "b") == "a\n\nb"
