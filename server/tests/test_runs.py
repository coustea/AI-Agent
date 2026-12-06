"""通用长任务的真实子进程、运行生命周期与事件恢复验证。"""

from __future__ import annotations

from unittest.mock import patch

from dataclasses import replace

import asyncio
import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from langchain_core.messages import BaseMessage, AIMessage
from sqlalchemy.dialects import mysql
from sqlalchemy.exc import IntegrityError
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.agent.contracts import RunResult, AgentEvent
from app.schemas.chat import SendRunReq
from app.services.chat import AgentUnavailableError, ChatService, buffer_event
from app.agent.contracts import ChatPrincipal
from app.agent.backend import build_backend
from app.config import settings
from app.models import AgentRun, RunEvent
from tests.conftest import make_test_client
from tests.test_chat_api_sse import ScriptAgent, login, parse_sse


class CommandAgent:
    """脚本决策替身，通过真实 Bash 记录等待期间的推理次数。"""

    enabled = True
    cfg = settings

    def __init__(self, command: str) -> None:
        """保存命令及外部可观察的运行状态。"""
        self.command = command
        self.calls = 0
        self.started = asyncio.Event()

    async def stream_run(
        self, messages: list[BaseMessage], result: RunResult, *, principal: ChatPrincipal, enable_thinking: bool = False,
    ) -> AsyncIterator[AgentEvent]:
        """先执行命令，再模拟一次最终决策，等待期间不增加计数。"""
        self.calls += 1
        result.context_messages = list(messages)
        self.started.set()
        from app.agent.tutor import TutorAgent
        from tests.test_file_writing import FileModel
        with patch("app.agent.tutor.build_chat_model", return_value=FileModel(responses=[
            AIMessage(content="", tool_calls=[{"id": "command", "name": "execute", "args": {"command": self.command}}]),
            AIMessage(content="已验证执行完成"),
        ])):
            agent = TutorAgent(cfg=settings)
        async for event in agent.stream_run(messages, result, principal=principal, enable_thinking=enable_thinking):
            yield event
        self.calls += 1
        result.final_message = AIMessage(content="已验证执行完成")
        yield "message", {"text": "已验证执行完成", "call_id": "m2"}


async def test_idle_sse_pings_without_cancelling_execution(
    test_engine: Any, temp_roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """模型或命令等待期间持续保活，心跳不落库且不增加业务游标。"""
    import fastapi.routing

    monkeypatch.setattr(fastapi.routing, "_PING_INTERVAL", 0.02)
    agent = CommandAgent("sleep .15; printf 'OK'")
    async with make_test_client(agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1]) as client:
        headers = await login(client)
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        run = (await client.post(f"/api/v1/conversations/{conv}/runs", headers=headers,
                                json={'action': 'send', 'content': [{'type': 'text', 'text': "等待"}]})).json()["data"]["id"]
        response = await client.get(f"/api/v1/runs/{run}/events", headers=headers)
        assert ": ping\n\n" in response.text
        assert response.headers["x-accel-buffering"] == "no"
        frames = parse_sse(response.text)
        assert frames[-1][1]["status"] == "completed" and agent.calls == 2
        async with AsyncSession(test_engine) as session:
            rows = (await session.exec(select(RunEvent).where(RunEvent.run_id == run))).all()
            assert all(row.name != "ping" for row in rows)


async def test_run_inherits_host_env_without_injecting_workspace_vars(
    test_engine: Any, temp_roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HTTP 启动的实际命令原生继承宿主机系统环境，不注入工作区变量。"""
    monkeypatch.setenv("HOST_SYSTEM_MARKER", "visible-to-agent")
    monkeypatch.delenv("WORKSPACE", raising=False)
    agent = CommandAgent('test "$HOST_SYSTEM_MARKER" = "visible-to-agent" && test -z "$WORKSPACE" && pwd > output/pwd.txt')
    async with make_test_client(agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1]) as client:
        headers = await login(client)
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        run = (await client.post(f"/api/v1/conversations/{conv}/runs", headers=headers, json={'action': 'send', 'content': [{'type': 'text', 'text': "检查环境"}]})).json()["data"]["id"]
        events = parse_sse((await client.get(f"/api/v1/runs/{run}/events", headers=headers)).text)
        assert events[-1][0] == "done" and events[-1][1]["status"] == "completed"
        output = next(temp_roots[0].rglob("output/pwd.txt"))
        assert output.read_text().strip() == str(output.parent.parent)


async def test_http_disconnect_replays_tool_events_and_checks_ownership(
    test_engine: Any, temp_roots: tuple[Path, Path],
) -> None:
    """真实 HTTP 订阅取消不停止命令；重连按游标补发且禁止越权。"""
    agent = CommandAgent("printf 'START\\n'; sleep .5; printf 'END\\n'")
    async with make_test_client(agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1]) as client:
        headers = await login(client)
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        accepted = await client.post(f"/api/v1/conversations/{conv}/runs", headers=headers, json={'action': 'send', 'content': [{'type': 'text', 'text': "长任务"}]})
        assert accepted.status_code == 202
        run_id = accepted.json()["data"]["id"]
        await agent.started.wait()
        observer = asyncio.create_task(client.get(f"/api/v1/runs/{run_id}/events", headers=headers))
        await asyncio.sleep(.1)
        observer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await observer
        assert agent.calls == 1
        assert (await client.get(f"/api/v1/runs/{run_id}", headers=headers)).json()["data"]["status"] == "running"
        events = parse_sse((await client.get(f"/api/v1/runs/{run_id}/events", headers=headers)).text)
        cursors = [data["cursor"] for _, data in events]
        assert cursors == sorted(set(cursors)) and agent.calls == 2
        assert events[-1][0] == "done"
        replay = parse_sse((await client.get(f"/api/v1/runs/{run_id}/events?after={cursors[0]}", headers=headers)).text)
        assert replay == events[1:]
        executed = next(data for name, data in events if name == "progress" and data.get("name") == "execute" and data["state"] == "completed")
        assert "START" in executed["result"] and "END" in executed["result"]
        assert all(name != "execution" for name, _ in events)
        other = await client.post("/api/v1/auth/register", json={"username": "Other", "email": "other@example.com", "password": "password123"})
        other_headers = {"Authorization": "Bearer " + other.json()["data"]["token"]}
        for url in [f"/api/v1/runs/{run_id}", f"/api/v1/runs/{run_id}/events"]:
            assert (await client.get(url, headers=other_headers)).status_code == 404
        assert (await client.post(f"/api/v1/conversations/{conv}/messages", headers=headers, json={'action': 'send', 'content': [{'type': 'text', 'text': "旧接口"}]})).status_code == 405


async def test_cancel_stops_graph_and_persists_terminal_state(
    test_engine: Any, temp_roots: tuple[Path, Path],
) -> None:
    """取消图及运行状态保持幂等，原生命令线程可继续直至自然结束。"""
    agent = CommandAgent("(sleep .5; echo escaped > output/escaped.txt) & wait")
    async with make_test_client(agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1]) as client:
        headers = await login(client)
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        run = (await client.post(f"/api/v1/conversations/{conv}/runs", headers=headers, json={'action': 'send', 'content': [{'type': 'text', 'text': "执行"}]})).json()["data"]
        await agent.started.wait()
        await asyncio.sleep(.1)
        for _ in range(2):
            stopped = await client.post(f"/api/v1/runs/{run['id']}/cancel", headers=headers)
            assert stopped.json()["data"]["status"] == "cancelled"
        await asyncio.sleep(.55)
        assert list(temp_roots[0].rglob("escaped.txt"))
        async with AsyncSession(test_engine, expire_on_commit=False) as session:
            current = await session.get(AgentRun, run["id"])
            assert current.status == "cancelled" and current.active_key is None


async def test_restart_marks_unfinished_and_does_not_reexecute(
    test_engine: Any, temp_roots: tuple[Path, Path],
) -> None:
    """重启仅结束遗留状态，不重放未知副作用；已完成记录保持不变。"""
    async with AsyncSession(test_engine, expire_on_commit=False) as session:
        pending = AgentRun(user_id="u", conversation_id="c", active_key="c", status="running")
        done = AgentRun(user_id="u", conversation_id="d", status="completed")
        session.add_all([pending, done])
        await session.commit()
    agent = CommandAgent("false")
    agent = agent
    agent.cfg = replace(settings, chat_workspace_dir=temp_roots[0], memory_dir=temp_roots[1])
    service = ChatService(agent=agent)
    await service.start()
    async with AsyncSession(test_engine, expire_on_commit=False) as session:
        restored = await session.get(AgentRun, pending.id)
        assert restored.status == "interrupted" and restored.active_key is None
        assert (await session.get(AgentRun, done.id)).status == "completed"
        events = (await session.exec(select(RunEvent).where(RunEvent.run_id == pending.id))).all()
        assert events == []
    assert agent.calls == 0


async def test_terminal_run_cannot_be_overwritten(
    test_engine: Any, temp_roots: tuple[Path, Path],
) -> None:
    """完成后的取消和重复收尾不能修改终态或追加矛盾事件。"""
    from app.repositories import chat as repo

    agent = ScriptAgent()
    agent.cfg = replace(settings, chat_workspace_dir=temp_roots[0], memory_dir=temp_roots[1])
    service = ChatService(agent=agent)
    async with AsyncSession(test_engine, expire_on_commit=False) as session:
        conversation = await repo.create_conversation(session, "u")
        run = AgentRun(user_id="u", conversation_id=conversation.id, status="completed")
        session.add(run)
        await session.commit()
    stopped = await service.cancel_run("u", run.id)
    assert stopped.status == "completed"
    finished = await service._finish_run(run.id, "interrupted", "late shutdown", [
        RunEvent(run_id=run.id, name="error", data={"message": "late error"}),
    ])
    assert finished.status == "completed" and not finished.error
    async with AsyncSession(test_engine) as session:
        assert not (await session.exec(select(RunEvent).where(RunEvent.run_id == run.id))).all()


async def test_conversation_lock_refreshes_loaded_state(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """互斥查询使用 MySQL 行锁，并刷新会话中已经加载的身份映射。"""
    from app.repositories import chat as repo

    conversation = await repo.create_conversation(db_session, "u")
    await db_session.commit()
    execute = db_session.exec
    statements: list[Any] = []

    async def capture(statement: Any, *args: Any, **kwargs: Any) -> Any:
        """记录实际查询以验证 MySQL 编译和刷新选项。"""
        statements.append(statement)
        return await execute(statement, *args, **kwargs)

    monkeypatch.setattr(db_session, "exec", capture)
    await repo.get_conversation(db_session, conversation.id, "u", lock=True)
    assert "FOR UPDATE" in str(statements[0].compile(dialect=mysql.dialect()))
    assert statements[0].get_execution_options()["populate_existing"] is True


async def test_immediate_cancel_and_shutdown_release_queued_run(
    test_engine: Any, temp_roots: tuple[Path, Path],
) -> None:
    """任务尚未开始时停止也必须提交终态并释放唯一约束。"""
    from app.repositories import chat as repo

    agent = ScriptAgent()
    agent.cfg = replace(settings, chat_workspace_dir=temp_roots[0], memory_dir=temp_roots[1])
    service = ChatService(agent=agent)
    async with AsyncSession(test_engine, expire_on_commit=False) as session:
        conv = await repo.create_conversation(session, "u")
        await session.commit()
        run = await service.start_run(session, user_id="u", conversation_id=conv.id, payload=SendRunReq(action="send", content=[{"type": "text", "text": "测试"}]))
        assert (await service.cancel_run("u", run.id)).active_key is None
        from app.models import Message
        async with AsyncSession(test_engine) as saved_session:
            questions = (await saved_session.exec(select(Message).where(Message.conversation_id == conv.id, Message.role == "user"))).all()
            assert len(questions) == 1 and questions[0].content == [{"type": "text", "text": "测试"}]
        run = await service.start_run(session, user_id="u", conversation_id=conv.id, payload=SendRunReq(action="send", content=[{"type": "text", "text": "再次"}]))
        await service.close()
        assert (await service.get_run("u", run.id)).status == "interrupted"


async def test_shutdown_during_submission_does_not_start_a_late_task(
    db_session: AsyncSession, test_engine: Any, temp_roots: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """提交事务期间发生服务关闭，持久化的运行必须中断且不能启动后台任务。"""
    from app.repositories import chat as repo

    agent = ScriptAgent()
    agent = agent
    agent.cfg = replace(settings, chat_workspace_dir=temp_roots[0], memory_dir=temp_roots[1])
    service = ChatService(agent=agent)
    conversation = await repo.create_conversation(db_session, "u")
    await db_session.commit()
    commit = db_session.commit

    async def commit_and_close() -> None:
        """在提交返回前完成关闭，复现任务注册与关闭快照之间的竞争。"""
        await commit()
        await service.close()

    monkeypatch.setattr(db_session, "commit", commit_and_close)
    with pytest.raises(AgentUnavailableError):
        await service.start_run(db_session, user_id="u", conversation_id=conversation.id,
                                payload=SendRunReq(action="send", content=[{"type": "text", "text": "提交与关闭竞争"}]))
    assert not service._tasks and not agent.started.is_set()
    async with AsyncSession(test_engine) as session:
        run = (await session.exec(select(AgentRun))).one()
        assert run.status == "interrupted" and run.active_key is None


async def test_unrelated_integrity_error_is_not_reported_as_busy(
    db_session: AsyncSession, temp_roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """只有真实会话占用才能返回冲突，其余数据库约束错误必须保留根因。"""
    from app.repositories import chat as repo

    agent = ScriptAgent()
    agent.cfg = replace(settings, chat_workspace_dir=temp_roots[0], memory_dir=temp_roots[1])
    service = ChatService(agent=agent)
    conversation = await repo.create_conversation(db_session, "u")
    await db_session.commit()
    error = IntegrityError("INSERT message", {}, ValueError("unrelated constraint"))

    async def fail_save(*args: Any, **kwargs: Any) -> None:
        """模拟用户消息的约束失败，事务中没有其他活动运行。"""
        raise error

    monkeypatch.setattr(repo, "save_user_turn", fail_save)
    with pytest.raises(IntegrityError) as caught:
        await service.start_run(db_session, user_id="u", conversation_id=conversation.id,
                                payload=SendRunReq(action="send", content=[{"type": "text", "text": "约束错误"}]))
    assert caught.value is error and not service._tasks


async def test_native_large_execute_result_is_archived_without_legacy_log_api(
    test_engine: Any, temp_roots: tuple[Path, Path],
) -> None:
    """大输出使用原生归档及工具事件，不产生虚假的完整命令日志接口。"""
    import shlex
    import sys
    agent = CommandAgent(shlex.quote(sys.executable) + " -c " + shlex.quote("print('中' * 100000)"))
    async with make_test_client(agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1]) as client:
        headers = await login(client)
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        run = (await client.post(f"/api/v1/conversations/{conv}/runs", headers=headers, json={'action': 'send', 'content': [{'type': 'text', 'text': "输出"}]})).json()["data"]["id"]
        events = parse_sse((await client.get(f"/api/v1/runs/{run}/events", headers=headers)).text)
        tools = [data for name, data in events if name == "progress" and data.get("name") == "execute"]
        assert [data["state"] for data in tools] == ["running", "completed"]
        assert len(tools[-1]["result"]) <= 300
        archives = list(temp_roots[0].rglob("large_tool_results/*"))
        assert any(path.is_file() and "中" in path.read_text() for path in archives)
        assert all(name != "execution" for name, _ in events)
        assert (await client.get("/api/v1/executions/removed/logs", headers=headers)).status_code == 404


def test_stream_delta_events_merge_until_boundary() -> None:
    """连续正文分片合并为一条事件，重置换行和类型切换保留边界。"""
    pending: list[RunEvent] = []
    buffer_event(pending, "run", "message", {"call_id": "c1", "text": "你"})
    buffer_event(pending, "run", "message", {"call_id": "c1", "text": "好"})
    buffer_event(pending, "run", "message", {"call_id": "c1", "text": "", "reset": True})
    buffer_event(pending, "run", "message", {"call_id": "c1", "text": "新回答"})
    buffer_event(pending, "run", "thinking", {"call_id": "c1", "text": "思考"})
    assert [(event.name, event.data) for event in pending] == [
        ("message", {"call_id": "c1", "text": "你好"}),
        ("message", {"call_id": "c1", "text": "", "reset": True}),
        ("message", {"call_id": "c1", "text": "新回答"}),
        ("thinking", {"call_id": "c1", "text": "思考"}),
    ]
