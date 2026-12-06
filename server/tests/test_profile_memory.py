"""学习者画像与 /memory/AGENTS.md 双向同步单元测试。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models import LearnerProfile, User
from app.services import profile as profile_service
from tests.conftest import make_test_client


class _DisabledAgent:
    """占位禁用 Agent。"""

    enabled: bool = False


@pytest.mark.asyncio
async def test_learner_profile_and_agents_md_bidirectional_sync(
    test_engine: Any,
    temp_roots: tuple[Path, Path],
) -> None:
    """验证更新画像生成 AGENTS.md，以及 Agent 修改 AGENTS.md 后能反向同步回 MySQL。"""
    ws, mem = temp_roots
    async with make_test_client(agent=_DisabledAgent(), workspace_root=ws, memory_root=mem) as client:
        reg = await client.post(
            "/api/v1/auth/register",
            json={"username": "Bob", "email": "bob@example.com", "password": "password123"},
        )
        token = reg.json()["data"]["token"]
        user_id = reg.json()["data"]["user"]["id"]
        headers = {"Authorization": f"Bearer {token}"}

        # 首次读取自动创建默认画像
        first = await client.get("/api/v1/learner-profile", headers=headers)
        assert first.status_code == 200
        assert first.json()["data"]["proficiency_level"] == "intermediate"

        # 更新结构化画像并核实 AGENTS.md 已落盘
        upd = await client.put(
            "/api/v1/learner-profile",
            headers=headers,
            json={
                "background": "计算机专业大三",
                "learning_goal": "攻克操作系统并发与内存管理",
                "proficiency_level": "advanced",
                "learning_style": "code_first",
                "preferred_languages": ["Python", "Go", "Python"],
                "weak_points": ["页表置换", "死锁避免"],
                "memory_notes": "- 偏好先看最小可运行代码",
            },
        )
        assert upd.status_code == 200
        data = upd.json()["data"]
        assert data["preferred_languages"] == ["Python", "Go"]

        agents_md = profile_service.user_agents_md_path(user_id, mem)
        assert agents_md.exists()
        raw = agents_md.read_text(encoding="utf-8")
        assert "计算机专业大三" in raw
        assert "攻克操作系统并发与内存管理" in raw
        assert "- 偏好先看最小可运行代码" in raw

        # 模拟 Agent 通过 edit_file 更新 AGENTS.md 长期记忆段落
        edited = raw.replace(
            "- 偏好先看最小可运行代码",
            "- 偏好先看最小可运行代码\n- 对 LRU 与 Clock 算法边界易混淆，需画访问序列示例",
        )
        agents_md.write_text(edited, encoding="utf-8")

        reloaded = await client.get("/api/v1/learner-profile", headers=headers)
        assert reloaded.status_code == 200
        assert "LRU 与 Clock 算法边界" in reloaded.json()["data"]["memory_notes"]


async def test_sync_memory_from_disk_creates_and_syncs(
    db_session: AsyncSession, temp_roots: tuple[Path, Path],
) -> None:
    """验证对话前初始化画像与记忆文件，并同步已有文件中的 Agent 笔记。"""
    _, memory_root = temp_roots
    user = User(email="memory@example.com", username="Memory", password_hash="unused")
    db_session.add(user)
    await db_session.commit()

    _, path = await profile_service.sync_memory_from_disk(db_session, user.id, memory_root)
    assert path.is_file()
    assert "学习者基础画像" in path.read_text(encoding="utf-8")

    content = (
        "# Agent 自定义笔记\n<!-- AGENT_MEMORY_START -->\n"
        "- 偏好先看 Go 示例\n<!-- AGENT_MEMORY_END -->\n"
    )
    path.write_text(content, encoding="utf-8")
    _, synced_path = await profile_service.sync_memory_from_disk(db_session, user.id, memory_root)
    assert synced_path == path
    assert path.read_text(encoding="utf-8") == content
    profile = await db_session.get(LearnerProfile, user.id)
    assert profile is not None
    assert profile.memory_notes == "- 偏好先看 Go 示例"
