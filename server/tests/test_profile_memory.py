"""聊天自动生成学习画像、只读记忆投影与后台更新调度测试。"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.config.config import settings
from app.core.database import readonly_session
from app.chat_records import ROLE_ASSISTANT, ROLE_USER, text_blocks
from app.core.database import utcnow
from app.models import ConversationTurn, LearnerProfile, User
from app.repositories import conversation as conversation_repo
from app.services import messages as messages_service
from app.schemas.profile import LearnerProfileData
from app.services import learner_profile as profile_service
from tests.conftest import make_test_client
from tests.test_chat_api_sse import ScriptAgent, login
from tests.token_support import make_model_spec


class _DisabledAgent:
    """占位禁用 Agent，仅用于账号与非对话端点测试。"""

    enabled = False


def _sample_profile(summary: str = "正在学习操作系统基础。") -> LearnerProfileData:
    """构造符合新画像与图谱契约的测试数据。"""
    return LearnerProfileData.model_validate({
        "summary": summary,
        "learning_goals": ["掌握虚拟内存与页表"],
        "background": "计算机专业学生",
        "explanation_preferences": ["先讲原理再给代码", "需要图示"],
        "preferred_languages": ["Python", "Go"],
        "graph": {
            "nodes": [
                {
                    "id": "virtual-memory",
                    "label": "虚拟内存",
                    "status": "learning",
                    "is_current_focus": True,
                    "note": "正在理解地址空间隔离",
                },
                {
                    "id": "page-table",
                    "label": "页表",
                    "status": "weak",
                    "is_current_focus": True,
                    "note": "多级页表索引仍有混淆",
                },
            ],
            "edges": [
                {
                    "id": "virtual-memory->page-table",
                    "source": "virtual-memory",
                    "target": "page-table",
                    "relation": "prerequisite",
                },
            ],
        },
    })


async def _create_turn(
    session: AsyncSession, *, user_id: str, conversation_id: str,
) -> ConversationTurn:
    """创建测试轮次。"""
    turn = ConversationTurn(
        user_id=user_id, conversation_id=conversation_id, created_at=utcnow(),
    )
    session.add(turn)
    await session.flush()
    return turn


async def _seed_messages(session: AsyncSession, user_id: str) -> tuple[str, int]:
    """创建用户会话并写入一轮用户与助手消息，返回会话 ID 与最后消息 ID。"""
    user = User(id=user_id, email=f"{user_id}@example.com", username="Learner", password_hash="x")
    session.add(user)
    conversation = await conversation_repo.create_conversation(session, user_id)
    turn = await _create_turn(session, user_id=user_id, conversation_id=conversation.id)
    user_message_id = await messages_service.append_message(
        session,
        user_id=user_id,
        conversation_id=conversation.id,
        turn_id=turn.id,
        run_id="run-1",
        role=ROLE_USER,
        content_blocks=text_blocks("我在学操作系统，多级页表和 TLB 总是混。"),
    )
    assistant_message_id = await messages_service.append_message(
        session,
        user_id=user_id,
        conversation_id=conversation.id,
        turn_id=turn.id,
        run_id="run-1",
        role=ROLE_ASSISTANT,
        content_blocks=text_blocks("我们先从地址转换过程讲起。"),
    )
    await session.commit()
    return conversation.id, max(user_message_id, assistant_message_id)


@pytest.mark.asyncio
async def test_registration_does_not_initialize_profile_or_memory_file(
    test_engine: Any, temp_roots: tuple[Path, Path],
) -> None:
    """注册和首次读取都不创建默认画像或手写记忆文件；PUT 更新入口已移除。"""
    ws, mem = temp_roots
    async with make_test_client(agent=_DisabledAgent(), workspace_root=ws, memory_root=mem) as client:
        headers = await login(client)
        profile = await client.get("/api/v1/learner-profile", headers=headers)
        assert profile.status_code == 200
        assert profile.json()["data"] == {"profile": None}
        updated = await client.put(
            "/api/v1/learner-profile",
            headers=headers,
            json={"summary": "不应再支持手动更新"},
        )
        assert updated.status_code in {404, 405}
        user_id = (await client.get("/api/v1/profile", headers=headers)).json()["data"]["id"]
        assert not profile_service.user_agents_md_path(user_id, mem).exists()
    async with AsyncSession(test_engine) as session:
        assert (await session.exec(select(LearnerProfile))).all() == []


@pytest.mark.asyncio
async def test_profile_updates_incrementally_from_chat_and_renders_memory(
    db_session: AsyncSession, temp_roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """成功对话按游标增量生成画像、写库并渲染只读 Tutor 记忆。"""
    _, memory_root = temp_roots
    user_id = "profile-user"
    conversation_id, latest_id = await _seed_messages(db_session, user_id)
    calls: list[dict[str, Any]] = []

    async def fake_extract(existing: Any, conversation: list[dict[str, str]], **kwargs: Any) -> LearnerProfileData:
        """记录抽取输入并返回确定的画像。"""
        calls.append({
            "existing": existing,
            "conversation": conversation,
            "model_spec": kwargs["model_spec"],
        })
        return _sample_profile()

    monkeypatch.setattr(profile_service, "_extract_profile", fake_extract)
    spec = make_model_spec(model="test/model")
    updated = await profile_service.update_profile_for_user(
        user_id,
        model_spec=spec,
        memory_root=memory_root,
    )
    assert updated is True
    assert calls[0]["existing"] is None
    assert [item["role"] for item in calls[0]["conversation"]] == ["user", "assistant"]
    assert "多级页表" in calls[0]["conversation"][0]["content"]
    assert calls[0]["model_spec"].id == "test/model"

    async with readonly_session() as session:
        row = await session.get(LearnerProfile, user_id)
        assert row is not None
        assert row.last_synced_message_id == latest_id
        stored = LearnerProfileData.model_validate(row.data)
        assert stored.summary == "正在学习操作系统基础。"
        response = await profile_service.get_learner_profile(session, user_id)
        assert response is not None
        assert response.graph.nodes[1].status == "weak"

    memory_path = profile_service.user_agents_md_path(user_id, memory_root)
    rendered = memory_path.read_text(encoding="utf-8")
    assert "## 摘要" in rendered
    assert "虚拟内存" in rendered
    assert "页表" in rendered
    assert "前置知识" in rendered
    assert "AGENT_MEMORY_START" not in rendered

    # 没有新消息时重复运行跳过模型调用。
    skipped = await profile_service.update_profile_for_user(
        user_id,
        model_spec=spec,
        memory_root=memory_root,
    )
    assert skipped is False
    assert len(calls) == 1

    # 只有助手消息、没有新的用户文字消息时也不调用模型。
    assistant_turn = await _create_turn(
        db_session, user_id=user_id, conversation_id=conversation_id,
    )
    await messages_service.append_message(
        db_session,
        user_id=user_id,
        conversation_id=conversation_id,
        turn_id=assistant_turn.id,
        run_id="run-1",
        role=ROLE_ASSISTANT,
        content_blocks=text_blocks("补充：页表项包含权限位。"),
    )
    await db_session.commit()
    skipped_without_user = await profile_service.update_profile_for_user(
        user_id,
        model_spec=spec,
        memory_root=memory_root,
    )
    assert skipped_without_user is False
    assert len(calls) == 1

    # 追加新一轮消息后，仅把新消息和已有画像交给抽取器。
    new_turn = await _create_turn(
        db_session, user_id=user_id, conversation_id=conversation_id,
    )
    new_user_id = await messages_service.append_message(
        db_session,
        user_id=user_id,
        conversation_id=conversation_id,
        turn_id=new_turn.id,
        run_id="run-2",
        role=ROLE_USER,
        content_blocks=text_blocks("我希望更多代码示例。"),
    )
    new_assistant_id = await messages_service.append_message(
        db_session,
        user_id=user_id,
        conversation_id=conversation_id,
        turn_id=new_turn.id,
        run_id="run-2",
        role=ROLE_ASSISTANT,
        content_blocks=text_blocks("好的，下面给出最小示例。"),
    )
    await db_session.commit()
    updated_again = await profile_service.update_profile_for_user(
        user_id,
        model_spec=spec,
        memory_root=memory_root,
    )
    assert updated_again is True
    assert len(calls) == 2
    assert calls[1]["existing"] is not None
    assert [item["content"] for item in calls[1]["conversation"]] == [
        "补充：页表项包含权限位。",
        "我希望更多代码示例。",
        "好的，下面给出最小示例。",
    ]
    assert new_user_id and new_assistant_id


@pytest.mark.asyncio
async def test_profile_failure_keeps_previous_profile_and_cursor(
    db_session: AsyncSession, temp_roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """抽取失败不覆盖旧画像，也不推进同步游标。"""
    _, memory_root = temp_roots
    user_id = "profile-failure"
    conversation_id, latest_id = await _seed_messages(db_session, user_id)

    async def first_extract(*args: Any, **kwargs: Any) -> LearnerProfileData:
        """首次抽取返回确定的旧画像。"""
        return _sample_profile("旧画像")

    monkeypatch.setattr(profile_service, "_extract_profile", first_extract)
    spec = make_model_spec()
    assert await profile_service.update_profile_for_user(
        user_id, model_spec=spec, memory_root=memory_root,
    ) is True

    async def fail_extract(*args: Any, **kwargs: Any) -> LearnerProfileData:
        """模拟模型输出损坏。"""
        raise ValueError("invalid profile json")

    monkeypatch.setattr(profile_service, "_extract_profile", fail_extract)
    fail_turn = await _create_turn(
        db_session, user_id=user_id, conversation_id=conversation_id,
    )
    await messages_service.append_message(
        db_session,
        user_id=user_id,
        conversation_id=conversation_id,
        turn_id=fail_turn.id,
        run_id="run-fail",
        role=ROLE_USER,
        content_blocks=text_blocks("这次不更新画像。"),
    )
    await db_session.commit()
    updated = await profile_service.update_profile_for_user(
        user_id, model_spec=spec, memory_root=memory_root,
    )
    assert updated is False
    async with readonly_session() as session:
        row = await session.get(LearnerProfile, user_id)
        assert row is not None
        assert row.last_synced_message_id == latest_id
        data = LearnerProfileData.model_validate(row.data)
        assert data.summary == "旧画像"


@pytest.mark.asyncio
async def test_completed_run_schedules_profile_update_but_failed_run_does_not(
    test_engine: Any, temp_roots: tuple[Path, Path],
) -> None:
    """只有真正完成并持久化的运行才触发后台画像更新。"""
    agent = ScriptAgent()
    updater = _RecordingProfileUpdater()
    ws, mem = temp_roots
    async with make_test_client(
        agent=agent,
        workspace_root=ws,
        memory_root=mem,
        profile_updater=updater,
    ) as client:
        headers = await login(client)
        user_id = (await client.get("/api/v1/profile", headers=headers)).json()["data"]["id"]
        conversation_id = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        run_url = f"/api/v1/conversations/{conversation_id}/runs"
        started = await client.post(
            run_url,
            headers=headers,
            json={
                "action": "send",
                "content": [{"type": "text", "text": "我在学习页表"}],
                "reasoning": "high",
            },
        )
        assert started.status_code == 202
        run_id = started.json()["data"]["id"]
        completed = await client.get(f"/api/v1/runs/{run_id}/events", headers=headers)
        assert "event: end" in completed.text and '"status": "completed"' in completed.text
        await asyncio.wait_for(updater.called.wait(), timeout=2)
        assert len(updater.calls) == 1
        call = updater.calls[0]
        assert call["user_id"] == user_id
        assert call["run_id"] == run_id
        assert "reasoning" not in call

        agent.fail = True
        failed = await client.post(
            run_url,
            headers=headers,
            json={
                "action": "send",
                "content": [{"type": "text", "text": "这次运行会失败"}],
                "reasoning": "off",
            },
        )
        assert failed.status_code == 202
        failed_run_id = failed.json()["data"]["id"]
        failed_events = await client.get(f"/api/v1/runs/{failed_run_id}/events", headers=headers)
        assert "event: end" in failed_events.text and '"status": "failed"' in failed_events.text
        await asyncio.sleep(0.05)
        assert len(updater.calls) == 1


class _RecordingProfileUpdater:
    """记录成功运行触发的画像刷新上下文，不执行真实模型调用。"""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.called = asyncio.Event()

    def schedule(self, **kwargs: Any) -> None:
        """保存刷新参数并通知测试。"""
        self.calls.append(kwargs)
        self.called.set()

    async def close(self) -> None:
        """无后台任务需要关闭。"""
        return None


@pytest.mark.asyncio
async def test_profile_updater_serializes_and_merges_per_user(
    temp_roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同一用户的并发刷新请求合并为串行任务，并使用最新运行上下文。"""
    started = asyncio.Event()
    release = asyncio.Event()
    calls: list[dict[str, Any]] = []

    async def fake_update(user_id: str, **kwargs: Any) -> bool:
        """记录第一次调用并阻塞，验证第二个请求被合并到后续执行。"""
        calls.append({"user_id": user_id, "run_id": kwargs["run_id"]})
        if len(calls) == 1:
            started.set()
            await release.wait()
        return True

    monkeypatch.setattr(profile_service, "update_profile_for_user", fake_update)
    spec = make_model_spec()

    async def model_for(_user_id: str) -> Any:
        """返回测试模型规格。"""
        return spec

    updater = profile_service.LearnerProfileUpdater(
        replace(settings, memory_dir=temp_roots[1]),
        model_for=model_for,
    )
    updater.schedule(user_id="u1", run_id="r1")
    await asyncio.wait_for(started.wait(), timeout=1)
    updater.schedule(user_id="u1", run_id="r2")
    release.set()
    for _ in range(100):
        if len(calls) == 2:
            break
        await asyncio.sleep(0.01)
    await updater.close()
    assert len(calls) == 2
    assert [call["run_id"] for call in calls] == ["r1", "r2"]


@pytest.mark.asyncio
async def test_extract_profile_always_disables_reasoning(monkeypatch: pytest.MonkeyPatch) -> None:
    """后台画像 JSON 抽取固定使用 reasoning=off，避免占用思考 Token 或阻塞推理服务。"""
    captured: dict[str, Any] = {}

    class _FakeModel:
        async def ainvoke(self, _messages: Any) -> Any:
            return type("Resp", (), {"text": _sample_profile().model_dump_json()})()

    def fake_create(spec: Any, **kwargs: Any) -> Any:
        captured.update(model=spec.id, **kwargs)
        return _FakeModel()

    monkeypatch.setattr(profile_service, "create_chat_model", fake_create)
    await profile_service._extract_profile(
        None,
        [{"role": "user", "content": "学页表"}],
        model_spec=make_model_spec(model="demo"),
    )
    assert captured["model"] == "demo"
    assert captured["streaming"] is False
    assert captured["reasoning"] == "off"


def test_profile_schema_rejects_invalid_graph() -> None:
    """节点/边引用、自环、重复关系和当前关注上限均被拒绝。"""
    with pytest.raises(ValidationError):
        LearnerProfileData.model_validate({
            "graph": {
                "nodes": [{"id": "a", "label": "A", "status": "learning", "is_current_focus": True}],
                "edges": [{"id": "e", "source": "a", "target": "missing", "relation": "related"}],
            },
        })
    with pytest.raises(ValidationError):
        LearnerProfileData.model_validate({
            "graph": {
                "nodes": [{"id": "a", "label": "A", "status": "learning"}, {"id": "b", "label": "B", "status": "learning"}],
                "edges": [{"id": "e", "source": "a", "target": "a", "relation": "related"}],
            },
        })
    with pytest.raises(ValidationError):
        LearnerProfileData.model_validate({
            "graph": {
                "nodes": [{"id": "a", "label": "A", "status": "learning"}, {"id": "b", "label": "B", "status": "learning"}],
                "edges": [
                    {"id": "e1", "source": "a", "target": "b", "relation": "related"},
                    {"id": "e2", "source": "a", "target": "b", "relation": "related"},
                ],
            },
        })
    with pytest.raises(ValidationError):
        LearnerProfileData.model_validate({
            "graph": {
                "nodes": [
                    {"id": f"n{index}", "label": f"N{index}", "status": "learning", "is_current_focus": True}
                    for index in range(4)
                ],
            },
        })
    with pytest.raises(ValidationError):
        LearnerProfileData.model_validate({
            "graph": {
                "nodes": [
                    {"id": "same", "label": "A", "status": "learning"},
                    {"id": "same", "label": "B", "status": "weak"},
                ],
            },
        })
