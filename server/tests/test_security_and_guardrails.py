"""验证配置环境变量覆写、必需 JWT 密钥检查与 Shell 护栏边界。"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

import pytest

from app.agent.sandbox import check_shell_command, minimal_shell_env
from app.core import config as config_mod
from app.core.security import validate_jwt_secret


def test_env_overrides_and_jwt_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    """环境变量可覆写敏感配置；仅缺失的 JWT 密钥被启动校验拒绝。"""
    monkeypatch.setenv("MENTORLY_JWT_SECRET", "prod-secret-key-with-more-than-thirty-two-bytes-1234")
    monkeypatch.setenv("MENTORLY_LLM_BASE_URL", "https://gateway.example/v1")
    monkeypatch.setenv("MENTORLY_LLM_API_KEY", "sk_env_override_key")
    monkeypatch.setenv("MENTORLY_LLM_MODEL", "custom-model")
    monkeypatch.setenv("MENTORLY_CORS_ORIGINS", "https://a.example.edu, https://b.example.edu")
    cfg = config_mod.load_settings({
        "jwt": {"secret_key": "REPLACE_WITH_A_RANDOM_SECRET_AT_LEAST_32_BYTES"},
    })
    assert cfg.jwt_secret.startswith("prod-secret-key")
    assert cfg.llm.base_url == "https://gateway.example/v1"
    assert cfg.llm.api_key == "sk_env_override_key"
    assert cfg.llm.model == "custom-model"
    assert cfg.llm.enabled
    assert cfg.security.cors_origins == ("https://a.example.edu", "https://b.example.edu")
    validate_jwt_secret(cfg.jwt_secret)
    validate_jwt_secret("too-short")
    validate_jwt_secret("REPLACE_WITH_A_RANDOM_SECRET_AT_LEAST_32_BYTES")

    with pytest.raises(RuntimeError):
        validate_jwt_secret("")


def test_minimal_shell_env_keeps_only_base_runtime(tmp_path: Path) -> None:
    """子进程仅保留最小非敏感环境，HOME/TMP 指向工作区且 PATH 前置项目 Python 环境。"""
    workspace = tmp_path / "work"
    workspace.mkdir()
    cleaned = minimal_shell_env(workspace, {
        "PATH": "/usr/local/bin:/usr/bin",
        "HOME": "/Users/dev",
        "LC_ALL": "en_US.UTF-8",
        "VIRTUAL_ENV": "/app/.venv",
        "HF_HOME": "/cache/hf",
        "HOST_SYSTEM_MARKER": "from-host",
        "MENTORLY_JWT_SECRET": "secret",
        "OPENAI_API_KEY": "sk-123",
        "DATABASE_URL": "mysql://root:pw@localhost/db",
    })
    # 主机存在字体配置时允许自动注入，但该路径必须是真实存在的配置文件而非任意环境变量泄漏。
    fontconfig_file = cleaned.pop("FONTCONFIG_FILE", None)
    if fontconfig_file is not None:
        assert Path(fontconfig_file).is_file()
    socket_dir = cleaned.pop("AGENT_BROWSER_SOCKET_DIR", None)
    assert socket_dir is not None and len(socket_dir) < 40 and Path(socket_dir).is_dir()
    assert cleaned.pop("WORKSPACE") == str(workspace)
    assert cleaned.pop("SERVER_PYTHON") == sys.executable
    assert cleaned.pop("PYTHONDONTWRITEBYTECODE") == "1"
    assert cleaned == {
        "PATH": os.pathsep.join([str(Path(sys.prefix) / "bin"), "/usr/local/bin:/usr/bin"]),
        "HOME": str(workspace),
        "TMPDIR": str(workspace / ".temp"),
        "TMP": str(workspace / ".temp"),
        "TEMP": str(workspace / ".temp"),
        "LC_ALL": "en_US.UTF-8",
    }
    # 显式指定的字体配置应原样保留，同时仍过滤其他宿主变量。
    custom = minimal_shell_env(workspace, {
        "PATH": "/usr/bin",
        "FONTCONFIG_FILE": "/custom/fonts.conf",
        "SECRET": "x",
    })
    assert custom["FONTCONFIG_FILE"] == "/custom/fonts.conf" and "SECRET" not in custom
    # 传入 skills_dir 时注入 SKILLS_DIR 环境变量供 Shell 脚本直接定位技能。
    skills = tmp_path / "skills"
    skills.mkdir()
    with_skills = minimal_shell_env(workspace, {"PATH": "/usr/bin"}, skills_dir=skills)
    assert with_skills["SKILLS_DIR"] == str(skills.resolve())


def test_shell_guard_rm_workspace_rules(tmp_path: Path) -> None:
    """工作区内的 rm 自由放行；工作区外、根目录本身与只读技能的 rm 被拦截。"""
    ws = tmp_path / "chat" / "u1" / "c1"
    (ws / ".temp" / "video").mkdir(parents=True)
    (ws / "output").mkdir(parents=True)
    (ws / "attachments").mkdir(parents=True)

    for ok_cmd in (
        "rm -rf .temp/video",
        "rm -f output/old.pdf",
        "rm .temp/*.tmp",
        "rm -rf ./.temp/video && echo done",
        f"rm -f {ws / 'output' / 'draft.md'}",
        "rm -rf attachments/a.pdf",
    ):
        assert check_shell_command(ok_cmd, workspace_dir=ws) is None, ok_cmd

    for bad_cmd in (
        "rm -rf /",
        "rm -rf ~",
        "rm -rf ../other_conv",
        "rm -rf ../../u2",
        "rm -rf .",
        "rm -f /etc/hosts",
        "rm -rf $HOME/data",
    ):
        assert check_shell_command(bad_cmd, workspace_dir=ws) is not None, bad_cmd


def test_shell_guard_sensitive_paths_and_normal_tools(tmp_path: Path) -> None:
    """精准阻止配置密钥文件与跨用户目录访问，不误伤正常开发、文档和音视频命令。"""
    chat_root = tmp_path / "chat"
    mem_root = tmp_path / "memory"
    ws = chat_root / "u1" / "c1"
    ws.mkdir(parents=True)
    (chat_root / "u2" / "c2").mkdir(parents=True)
    (mem_root / "u1").mkdir(parents=True)
    (mem_root / "u2").mkdir(parents=True)
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text("jwt:\n  secret_key: secret\n", encoding="utf-8")

    guard_kwargs: dict[str, Any] = {
        "workspace_dir": ws,
        "protected_files": (cfg_file,),
        "isolated_roots": ((chat_root, "u1"), (mem_root, "u1")),
    }

    for ok_cmd in (
        "python -c 'print(1 + 2)'",
        "ffmpeg -y -i .temp/clip.mp4 output/final.mp4",
        "soffice --headless --convert-to pdf .temp/deck.pptx --outdir .temp/",
        "ls -la .temp output",
        f"cat {mem_root / 'u1' / 'AGENTS.md'}",
        f"cat {ws / 'output' / 'note.md'}",
    ):
        assert check_shell_command(ok_cmd, **guard_kwargs) is None, ok_cmd

    for bad_cmd in (
        f"cat {cfg_file}",
        f"python script.py --file={cfg_file}",
        f"echo leak > {cfg_file}",
        "cat ../../../config.yaml",
        f"cat {chat_root / 'u2' / 'c2' / 'secret.txt'}",
        f"ls {mem_root / 'u2'}",
        f"ls {chat_root}",
        "sudo ls",
        "env sudo ls",
        "env -u PATH sudo ls",
        "nice -n 10 sudo ls",
        "env -C /tmp rm -rf /",
        "/usr/bin/sudo ls",
    ):
        assert check_shell_command(bad_cmd, **guard_kwargs) is not None, bad_cmd
