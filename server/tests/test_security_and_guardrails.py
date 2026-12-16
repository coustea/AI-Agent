"""验证配置环境变量覆写、强 JWT 校验、Shell 护栏边界与后台维护清理。"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.agent.harness.middleware.tool_guard import check_command
from app.agent.runtime.backend import sanitize_shell_env
from app.core import config as config_mod
from app.core.database import utcnow
from app.core.redis import get_redis, run_checkpoint_key
from app.core.security import validate_jwt_secret
from app.models import AgentRun, Conversation
from app.services.maintenance import cleanup_expired_data


def test_env_overrides_and_jwt_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    """环境变量可覆写敏感配置；弱 JWT 密钥与占位符会被启动校验拒绝。"""
    monkeypatch.setenv("MENTORLY_JWT_SECRET", "prod-secret-key-with-more-than-thirty-two-bytes-1234")
    monkeypatch.setenv("MENTORLY_LLM_API_KEY", "nvapi-env-override")
    monkeypatch.setenv("MENTORLY_CORS_ORIGINS", "https://a.example.edu, https://b.example.edu")
    cfg = config_mod.load_settings({
        "jwt": {"secret_key": "REPLACE_WITH_A_RANDOM_SECRET_AT_LEAST_32_BYTES"},
        "agent": {"llm": {"provider": "nvidia", "base_url": "https://api.example/v1", "api_key": "old", "model": "m"}},
    })
    assert cfg.jwt_secret.startswith("prod-secret-key")
    assert cfg.agent.llm.api_key == "nvapi-env-override"
    assert cfg.security.cors_origins == ("https://a.example.edu", "https://b.example.edu")
    validate_jwt_secret(cfg.jwt_secret)

    for bad in ("", "too-short", "REPLACE_WITH_A_RANDOM_SECRET_AT_LEAST_32_BYTES", "CHANGE_ME_123456789012345678901234"):
        with pytest.raises(RuntimeError):
            validate_jwt_secret(bad)


def test_sanitize_shell_env_strips_secrets_preserves_runtime() -> None:
    """黑名单仅剔除业务和供应商凭据，完整保留系统与工具链运行环境变量。"""
    cleaned = sanitize_shell_env({
        "PATH": "/usr/local/bin:/usr/bin",
        "HOME": "/Users/dev",
        "VIRTUAL_ENV": "/app/.venv",
        "HF_HOME": "/cache/hf",
        "MENTORLY_JWT_SECRET": "secret",
        "OPENAI_API_KEY": "sk-123",
        "DATABASE_URL": "mysql://root:pw@localhost/db",
        "MY_PASSWORD": "pw",
    })
    assert cleaned["PATH"] == "/usr/local/bin:/usr/bin"
    assert cleaned["VIRTUAL_ENV"] == "/app/.venv"
    assert cleaned["HF_HOME"] == "/cache/hf"
    for secret_key in ("MENTORLY_JWT_SECRET", "OPENAI_API_KEY", "DATABASE_URL", "MY_PASSWORD"):
        assert secret_key not in cleaned


def test_shell_guard_rm_workspace_rules(tmp_path: Path) -> None:
    """工作区内的 rm 自由放行；工作区外、根目录本身与只读附件的 rm 被精准拦截。"""
    ws = tmp_path / "chat" / "u1" / "c1"
    (ws / ".temp" / "video").mkdir(parents=True)
    (ws / "output").mkdir(parents=True)
    (ws / "attachments").mkdir(parents=True)

    # 工作区内任意文件与临时目录均允许 rm
    for ok_cmd in (
        "rm -rf .temp/video",
        "rm -f output/old.pdf",
        "rm .temp/*.tmp",
        "rm -rf ./.temp/video && echo done",
        f"rm -f {ws / 'output' / 'draft.md'}",
    ):
        assert check_command(ok_cmd, workspace_dir=ws) is None, ok_cmd

    # 工作区外、根目录、家目录与只读附件禁止 rm
    for bad_cmd in (
        "rm -rf /",
        "rm -rf ~",
        "rm -rf ../other_conv",
        "rm -rf ../../u2",
        "rm -rf .",
        "rm -rf attachments/a.pdf",
        "rm -f /etc/hosts",
        "rm -rf $HOME/data",
    ):
        assert check_command(bad_cmd, workspace_dir=ws) is not None, bad_cmd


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
        assert check_command(ok_cmd, **guard_kwargs) is None, ok_cmd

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
        "env find /",
    ):
        assert check_command(bad_cmd, **guard_kwargs) is not None, bad_cmd


@pytest.mark.usefixtures("test_engine")
async def test_maintenance_cleanup_purges_expired_records(
    db_session: AsyncSession, tmp_path: Path,
) -> None:
    """后台维护清理应删除超期软删除会话、其孤儿运行记录、工作区与 Redis 断点，保留未过期数据。"""
    now = utcnow()
    old_time = now - timedelta(days=40)
    ws_root = tmp_path / "chat"
    old_ws = ws_root / "u1" / "conv-old"
    keep_ws = ws_root / "u1" / "conv-keep"
    old_ws.mkdir(parents=True)
    keep_ws.mkdir(parents=True)

    db_session.add(Conversation(id="conv-old", user_id="u1", title="旧", deleted_at=old_time))
    db_session.add(Conversation(id="conv-keep", user_id="u1", title="新", deleted_at=now - timedelta(days=2)))
    db_session.add(AgentRun(id="run-old", user_id="u1", conversation_id="conv-old", status="completed", finished_at=old_time))
    db_session.add(AgentRun(id="run-keep", user_id="u1", conversation_id="conv-keep", status="completed", finished_at=now))
    await db_session.commit()

    redis = get_redis()
    await redis.set(run_checkpoint_key("conv-old"), '{"user_message_id": 1, "messages": [1]}')
    await redis.set(run_checkpoint_key("conv-keep"), '{"user_message_id": 2, "messages": [2]}')

    cfg = replace(
        config_mod.settings,
        chat_workspace_dir=ws_root,
        maintenance=replace(
            config_mod.settings.maintenance,
            deleted_conversation_retention_days=30,
        ),
    )
    stats = await cleanup_expired_data(cfg)
    assert stats == {"conversations": 1}
    assert not old_ws.exists()
    assert keep_ws.exists()
    remaining_runs = (await db_session.exec(select(AgentRun))).all()
    assert [r.id for r in remaining_runs] == ["run-keep"]
    assert await redis.get(run_checkpoint_key("conv-old")) is None
    assert await redis.get(run_checkpoint_key("conv-keep")) is not None
