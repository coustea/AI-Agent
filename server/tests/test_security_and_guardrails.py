"""验证配置环境变量覆写、强 JWT 校验、Shell 护栏边界、限流、配额与后台维护清理。"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from langchain_core.messages import AIMessage
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.agent.harness.middleware.tool_guard import check_command
from app.agent.roles.tutor import TutorAgent
from app.agent.runtime.backend import sanitize_shell_env
from app.core import config as config_mod
from app.core.database import utcnow
from app.core.security import validate_jwt_secret
from app.models import AgentRun, Conversation, RunEvent, UserDailyUsage
from app.services.maintenance import cleanup_expired_data
from app.services.quota import QuotaExceededError, check_run_quota, record_token_usage, utc_today
from tests.conftest import make_test_client
from tests.test_chat_api_sse import login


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
    ):
        assert check_command(bad_cmd, **guard_kwargs) is not None, bad_cmd


def test_rate_limit_buckets_remain_bounded_under_ip_flood(monkeypatch: pytest.MonkeyPatch) -> None:
    """即便大量不同源 IP 在窗口内同时访问，限流桶表也必须严格受限于上限防止内存泄漏。"""
    from app.api.middleware import rate_limit as rl_mod

    monkeypatch.setattr(rl_mod, "_MAX_BUCKETS", 4)
    mw = rl_mod.RateLimitMiddleware(app=None, security=config_mod.SecuritySettings())  # type: ignore[arg-type]
    for idx in range(12):
        assert mw._consume(f"auth:10.0.0.{idx}", limit=5, now=100.0) is None
    assert len(mw._buckets) <= 4


@pytest.mark.usefixtures("test_engine")
async def test_rate_limit_middleware_blocks_burst_auth(
    tmp_path: Path, temp_roots: tuple[Path, Path],
) -> None:
    """超过每分钟认证限流阈值时返回 429 标准错误与 Retry-After 响应头。"""
    cfg = replace(
        config_mod.settings,
        skills_dir=tmp_path / "skills",
        security=replace(config_mod.settings.security, auth_rate_limit_rpm=2),
    )
    cfg.skills_dir.mkdir()
    with patch("app.agent.roles.tutor.build_chat_model", return_value=None):
        agent = TutorAgent(cfg=cfg)
    async with make_test_client(agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1]) as client:
        for _ in range(2):
            resp = await client.post("/api/v1/auth/login", json={"email": "nobody@test.dev", "password": "wrong"})
            assert resp.status_code == 401
        limited = await client.post("/api/v1/auth/login", json={"email": "nobody@test.dev", "password": "wrong"})
        assert limited.status_code == 429
        assert "Retry-After" in limited.headers
        assert limited.json()["code"] == 42900


@pytest.mark.usefixtures("test_engine")
async def test_run_quota_and_token_ledger(db_session: AsyncSession) -> None:
    """校验跨会话并发运行数上限、当日 Token 限额及原子累加账本。"""
    cfg = replace(
        config_mod.settings,
        security=replace(
            config_mod.settings.security,
            max_concurrent_runs_per_user=1,
            daily_token_limit_per_user=5000,
        ),
    )
    await check_run_quota(db_session, "u-quota", cfg=cfg)

    db_session.add(AgentRun(user_id="u-quota", conversation_id="c-1", active_key="c-1", status="running"))
    await db_session.commit()
    with pytest.raises(QuotaExceededError, match="同时进行的对话任务已达上限"):
        await check_run_quota(db_session, "u-quota", cfg=cfg)

    # 释放活跃运行后测试日 Token 上限
    run = (await db_session.exec(select(AgentRun).where(AgentRun.user_id == "u-quota"))).one()
    run.active_key = None
    db_session.add(run)
    await db_session.commit()

    await record_token_usage(db_session, "u-quota", total_tokens=3000, cached_tokens=500)
    await record_token_usage(db_session, "u-quota", total_tokens=2500, cached_tokens=200)
    await db_session.commit()

    usage = (
        await db_session.exec(
            select(UserDailyUsage).where(
                UserDailyUsage.user_id == "u-quota",
                UserDailyUsage.usage_date == utc_today(),
            )
        )
    ).one()
    assert usage.run_count == 2
    assert usage.total_tokens == 5500
    assert usage.cached_tokens == 700

    with pytest.raises(QuotaExceededError, match="今日 Token"):
        await check_run_quota(db_session, "u-quota", cfg=cfg)


@pytest.mark.usefixtures("test_engine")
async def test_maintenance_cleanup_purges_expired_records(
    db_session: AsyncSession, tmp_path: Path,
) -> None:
    """后台维护清理应删除超期事件与超期软删除会话及工作区，保留未过期数据。"""
    now = utcnow()
    old_time = now - timedelta(days=40)
    ws_root = tmp_path / "chat"
    old_ws = ws_root / "u1" / "conv-old"
    keep_ws = ws_root / "u1" / "conv-keep"
    old_ws.mkdir(parents=True)
    keep_ws.mkdir(parents=True)

    db_session.add(Conversation(id="conv-old", user_id="u1", title="旧", deleted_at=old_time))
    db_session.add(Conversation(id="conv-keep", user_id="u1", title="新", deleted_at=now - timedelta(days=2)))
    db_session.add(AgentRun(id="run-old", user_id="u1", conversation_id="conv-keep", status="completed", finished_at=old_time))
    db_session.add(AgentRun(id="run-new", user_id="u1", conversation_id="conv-keep", status="completed", finished_at=now))
    db_session.add(RunEvent(run_id="run-old", name="message", data={"text": "old"}))
    db_session.add(RunEvent(run_id="run-new", name="message", data={"text": "new"}))
    await db_session.commit()

    cfg = replace(
        config_mod.settings,
        chat_workspace_dir=ws_root,
        maintenance=replace(
            config_mod.settings.maintenance,
            run_event_retention_days=30,
            deleted_conversation_retention_days=30,
        ),
    )
    stats = await cleanup_expired_data(cfg)
    assert stats == {"run_events": 1, "conversations": 1}
    assert not old_ws.exists()
    assert keep_ws.exists()
    remaining_events = (await db_session.exec(select(RunEvent))).all()
    assert [e.run_id for e in remaining_events] == ["run-new"]
