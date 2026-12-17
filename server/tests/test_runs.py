"""通用长任务的真实子进程、运行生命周期与事件恢复验证。"""

from __future__ import annotations

from unittest.mock import patch

from dataclasses import replace

import asyncio
import json
import os
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from langchain_core.messages import BaseMessage, AIMessage
from sqlalchemy.dialects import mysql
from sqlalchemy.exc import IntegrityError
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.agent.runtime.contracts import (
    STATUS_COMPLETED,
    AgentOutput,
    ChatPrincipal,
    RunOutcome,
    StreamEvent,
)
from app.schemas.chat import RegenerateRunReq, ResumeRunReq, RunResp, SendRunReq
from app.services.run_stream import append_timeline as _append_timeline
from app.services.runs import AgentUnavailableError, RunService
from app.core.config import settings
from app.core.redis import get_redis, run_checkpoint_key, run_events_key
from app.models import AgentRun, Message
from tests.conftest import make_test_client, run_to_end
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
        self,
        messages: list[BaseMessage],
        *,
        principal: ChatPrincipal,
        enable_thinking: bool = False,
        find_attachments: Any = None,
        resolve_attachment: Any = None,
        search_personal_knowledge: Any = None,
        enable_checkpoint: bool = True,
    ) -> AsyncIterator[AgentOutput]:
        """先执行命令，再模拟一次最终决策，等待期间不增加计数。"""
        from app.agent.harness.context.messages import build_snapshot
        self.calls += 1
        self.started.set()
        from app.agent.roles.tutor import TutorAgent
        from tests.test_file_writing import FileModel
        with patch("app.agent.roles.tutor.build_chat_model", return_value=FileModel(responses=[
            AIMessage(content="", tool_calls=[{"id": "command", "name": "execute", "args": {"command": self.command}}]),
            AIMessage(content="已验证执行完成"),
        ])):
            agent = TutorAgent(cfg=settings)
        outcome: RunOutcome | None = None
        async for item in agent.stream_run(
            messages,
            principal=principal,
            enable_thinking=enable_thinking,
            find_attachments=find_attachments,
            resolve_attachment=resolve_attachment,
            enable_checkpoint=enable_checkpoint,
        ):
            if isinstance(item, RunOutcome):
                outcome = item
            else:
                yield item
        if outcome is None or outcome.status != STATUS_COMPLETED:
            if outcome is not None:
                yield outcome
            return
        self.calls += 1
        final = AIMessage(content="已验证执行完成")
        yield StreamEvent("message", {"text": "已验证执行完成", "call_id": "m2"})
        base_messages = outcome.snapshot.messages if outcome and outcome.snapshot else messages
        yield RunOutcome(
            status=STATUS_COMPLETED,
            final_message=final,
            snapshot=await build_snapshot([*base_messages, final]),
            context_tokens=outcome.context_tokens if outcome else 0,
            context_breakdown=outcome.context_breakdown if outcome else None,
            tool_calls=outcome.tool_calls if outcome else (),
            peak_concurrency=outcome.peak_concurrency if outcome else 0,
            thinking_ms=outcome.thinking_ms if outcome else 0,
        )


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
        entries = await get_redis().xrange(run_events_key(run))
        assert all(fields.get("name") != "ping" for _, fields in entries)


async def test_run_uses_minimal_env_without_injecting_workspace_vars(
    test_engine: Any, temp_roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HTTP 启动的实际命令只获得最小基础环境，不继承任意宿主机变量，也不注入工作区变量。"""
    monkeypatch.setenv("HOST_SYSTEM_MARKER", "visible-to-agent")
    monkeypatch.delenv("WORKSPACE", raising=False)
    agent = CommandAgent('test -z "$HOST_SYSTEM_MARKER" && test -z "$WORKSPACE" && pwd > output/pwd.txt')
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
    """取消图及运行状态保持幂等，并立即终止本轮前台命令及其子进程组，防止延迟写入。"""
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
        assert not list(temp_roots[0].rglob("escaped.txt"))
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
    await get_redis().xadd(run_events_key(pending.id), {
        "name": "progress", "data": json.dumps({
            "type": "progress", "phase": "summary", "agent": "tutor", "name": "自动压缩上下文",
            "call_id": "restart-compaction", "state": "running", "elapsed_ms": 0,
        }),
    }, id="1-0")
    agent = CommandAgent("false")
    agent = agent
    agent.cfg = replace(settings, chat_workspace_dir=temp_roots[0], memory_dir=temp_roots[1])
    service = RunService(agent=agent)
    await service.start()
    async with AsyncSession(test_engine, expire_on_commit=False) as session:
        restored = await session.get(AgentRun, pending.id)
        assert restored.status == "interrupted" and restored.active_key is None
        assert restored.timeline[0]["data"]["state"] == "failed"
        assert (await session.get(AgentRun, done.id)).status == "completed"
    entries = await get_redis().xrange(run_events_key(pending.id))
    assert [fields["name"] for _, fields in entries] == ["progress", "progress", "end"]
    assert json.loads(entries[1][1]["data"])["state"] == "failed"
    assert agent.calls == 0


async def test_restart_preserves_partial_answer_until_manual_retry(
    db_session: AsyncSession, temp_roots: tuple[Path, Path],
) -> None:
    """恢复中断回答仅回放有效正文，保留检查点，手动重试使用本轮之前的输入。"""
    from app.repositories import chat as repo
    from app.services.chat import list_messages

    agent = ScriptAgent()
    agent.cfg = replace(settings, chat_workspace_dir=temp_roots[0], memory_dir=temp_roots[1])
    service = RunService(agent=agent)
    conv = await repo.create_conversation(db_session, "u")
    question = await repo.save_user_turn(
        db_session, conv, content=[{"type": "text", "text": "写一份复习提纲"}],
    )
    conv.context_messages = [{"type": "human", "data": {"content": "已完成工具检查点"}}]
    run = AgentRun(
        user_id="u", conversation_id=conv.id, user_message_id=question.id,
        active_key=conv.id, status="running",
    )
    db_session.add(run)
    await db_session.commit()
    redis = get_redis()
    events_key = run_events_key(run.id)
    for idx, (ev_name, ev_data) in enumerate([
        ("message", {"call_id": "m", "text": "旧回答"}),
        ("message", {"call_id": "m", "reset": True, "text": "新"}),
        ("thinking", {"text": "内部推理"}),
        ("message", {"call_id": "m", "text": "片段"}),
    ], start=1):
        await redis.xadd(
            events_key,
            {"name": ev_name, "data": json.dumps(ev_data, ensure_ascii=False)},
            id=f"{idx}-0",
        )
    await service.start()
    await service.start()
    await db_session.refresh(conv)
    await db_session.refresh(run)
    history = await list_messages(db_session, conv.id, "u")
    assert len(history) == 2 and not agent.inputs
    answer = history[-1]
    assert answer.status == run.status == "interrupted"
    assert answer.id == run.assistant_message_id and answer.run_id == run.id
    assert answer.content == [{"type": "text", "text": "新片段"}]
    assert "未自动重放" in answer.error
    assert conv.context_messages[-1]["data"]["content"] == "已完成工具检查点"
    assert conv.input_context == []
    replay = [(name, data) async for _, name, data in service.events(run, 0)]
    assert replay[-1] == ("end", {"status": "interrupted", "message": run.error, "message_id": answer.id})
    assert all(name != "done" for name, _ in replay)

    # 重生成也发生中断时，不替换已有回答。
    retry = AgentRun(
        user_id="u", conversation_id=conv.id, user_message_id=question.id,
        active_key=conv.id, action="regenerate", status="running",
    )
    db_session.add(retry)
    await db_session.commit()
    await service.start()
    assert await list_messages(db_session, conv.id, "u") == history
    assert not agent.inputs

    accepted = await service.start_run(
        db_session, user_id="u", conversation_id=conv.id, payload=RegenerateRunReq(action="regenerate"),
    )
    events = [name async for _, name, _ in service.events(accepted, 0)]
    assert events[-2:] == ["done", "end"]
    assert len(agent.inputs) == 1 and len(agent.inputs[0]) == 1
    assert "写一份复习提纲" in str(agent.inputs[0][0].content)
    history = await list_messages(db_session, conv.id, "u")
    assert len(history) == 2 and history[-1].status == "completed"
    assert history[-1].run_id == accepted.id
    await service.close()


async def test_terminal_run_cannot_be_overwritten(
    test_engine: Any, temp_roots: tuple[Path, Path],
) -> None:
    """完成后的取消和重复收尾不能修改终态或追加矛盾事件。"""
    from app.repositories import chat as repo

    agent = ScriptAgent()
    agent.cfg = replace(settings, chat_workspace_dir=temp_roots[0], memory_dir=temp_roots[1])
    service = RunService(agent=agent)
    async with AsyncSession(test_engine, expire_on_commit=False) as session:
        conversation = await repo.create_conversation(session, "u")
        run = AgentRun(user_id="u", conversation_id=conversation.id, status="completed")
        session.add(run)
        await session.commit()
    stopped = await service.cancel_run("u", run.id)
    assert stopped.status == "completed"
    finished = await service.finish_run(run.id, "interrupted", "late shutdown", [
        ("error", {"message": "late error"}),
    ])
    assert finished.status == "completed" and not finished.error
    assert await get_redis().xrange(run_events_key(run.id)) == []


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
    service = RunService(agent=agent)
    async with AsyncSession(test_engine, expire_on_commit=False) as session:
        conv = await repo.create_conversation(session, "u")
        await session.commit()
        run = await service.start_run(session, user_id="u", conversation_id=conv.id, payload=SendRunReq(action="send", content=[{"type": "text", "text": "测试"}]))
        cancelled = await service.cancel_run("u", run.id)
        assert cancelled.status == "cancelled"
        assert not hasattr(cancelled, "active_key")
        async with AsyncSession(test_engine) as saved_session:
            row = await saved_session.get(AgentRun, run.id)
            assert row is not None and row.active_key is None
            answer = await saved_session.get(Message, row.assistant_message_id)
            assert answer is not None and answer.status == "cancelled"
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
    service = RunService(agent=agent)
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
    service = RunService(agent=agent)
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
    """紧凑时间线归约器合并同调用正文分片、尊重 reset 语义、忽略思考并合并工具终态。"""
    timeline: list[dict[str, Any]] = []
    _append_timeline(timeline, "message", {"call_id": "c1", "text": "你"})
    _append_timeline(timeline, "message", {"call_id": "c1", "text": "好"})
    _append_timeline(timeline, "message", {"call_id": "c1", "text": "", "reset": True})
    _append_timeline(timeline, "message", {"call_id": "c1", "text": "新回答"})
    _append_timeline(timeline, "thinking", {"call_id": "c1", "text": "思考不入历史"})
    _append_timeline(timeline, "progress", {
        "type": "progress", "phase": "tool", "agent": "tutor", "call_id": "t1",
        "name": "read_file", "state": "running", "elapsed_ms": 0, "args": {"file_path": "a.md"},
    })
    _append_timeline(timeline, "progress", {
        "type": "progress", "phase": "tool", "agent": "tutor", "call_id": "t1",
        "name": "read_file", "state": "completed", "elapsed_ms": 42, "result": "ok",
    })
    assert timeline == [
        {"name": "message", "data": {"call_id": "c1", "text": "新回答"}},
        {"name": "progress", "data": {
            "type": "progress", "phase": "tool", "agent": "tutor", "call_id": "t1",
            "name": "read_file", "state": "completed", "elapsed_ms": 42,
            "args": {"file_path": "a.md"}, "result": "ok",
        }},
    ]


async def test_concurrent_conversations_execute_in_parallel_and_report_active_runs(
    test_engine: Any, temp_roots: tuple[Path, Path],
) -> None:
    """多会话并发执行异步 Shell 命令不互相阻塞，且列表准确返回活跃运行状态。"""
    agent = CommandAgent("sleep .5 && printf done > output/result.txt")
    async with make_test_client(agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1]) as client:
        headers = await login(client)
        conv1 = (await client.post("/api/v1/conversations", headers=headers, json={"title": "会话一"})).json()["data"]["id"]
        conv2 = (await client.post("/api/v1/conversations", headers=headers, json={"title": "会话二"})).json()["data"]["id"]

        started = time.monotonic()
        r1, r2 = await asyncio.gather(
            client.post(f"/api/v1/conversations/{conv1}/runs", headers=headers,
                        json={"action": "send", "content": [{"type": "text", "text": "任务一"}]}),
            client.post(f"/api/v1/conversations/{conv2}/runs", headers=headers,
                        json={"action": "send", "content": [{"type": "text", "text": "任务二"}]}),
        )
        assert r1.status_code == 202 and r2.status_code == 202
        run1 = r1.json()["data"]["id"]
        run2 = r2.json()["data"]["id"]

        await asyncio.sleep(0.05)
        convs = (await client.get("/api/v1/conversations", headers=headers)).json()["data"]
        active_map = {item["id"]: item["active_run"] for item in convs}
        assert active_map[conv1] is not None and active_map[conv1]["id"] == run1 and active_map[conv1]["action"] == "send"
        assert active_map[conv2] is not None and active_map[conv2]["id"] == run2 and active_map[conv2]["action"] == "send"

        e1, e2 = await asyncio.gather(
            client.get(f"/api/v1/runs/{run1}/events", headers=headers),
            client.get(f"/api/v1/runs/{run2}/events", headers=headers),
        )
        elapsed = time.monotonic() - started
        assert parse_sse(e1.text)[-1][1]["status"] == "completed"
        assert parse_sse(e2.text)[-1][1]["status"] == "completed"
        # 两个 sleep .5 并行总耗时应低于串行耗时下限 (1.0s)
        assert elapsed < 0.98
        assert len(list(temp_roots[0].rglob("output/result.txt"))) == 2

        convs_after = (await client.get("/api/v1/conversations", headers=headers)).json()["data"]
        assert all(item["active_run"] is None for item in convs_after)


async def test_user_run_stream_pushes_snapshot_and_isolates_users(
    test_engine: Any, temp_roots: tuple[Path, Path],
) -> None:
    """用户级状态 SSE 推送活跃快照及多会话实时状态流转，并严格按用户隔离。"""
    from contextlib import aclosing

    agent = ScriptAgent()
    async with make_test_client(agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1]) as client:
        headers_a = await login(client)
        reg_b = await client.post("/api/v1/auth/register", json={
            "username": "OtherB", "email": "otherb@example.com", "password": "password123",
        })
        headers_b = {"Authorization": "Bearer " + reg_b.json()["data"]["token"]}

        conv_a1 = (await client.post("/api/v1/conversations", headers=headers_a)).json()["data"]["id"]
        conv_a2 = (await client.post("/api/v1/conversations", headers=headers_a)).json()["data"]["id"]
        conv_b = (await client.post("/api/v1/conversations", headers=headers_b)).json()["data"]["id"]

        # 验证认证鉴权后的真实 HTTP SSE 路由与跨用户隔离（ASGITransport 需流结束才返回响应体，由 close() 收尾）。
        run_service = client._transport.app.state.run_service  # type: ignore[attr-defined]
        stream_task = asyncio.create_task(client.get("/api/v1/runs/stream", headers=headers_a))
        await asyncio.sleep(0.05)

        # 同时验证直接消费异步生成器在无关闭时首帧 snapshot 立即可达。
        user_a_id = (await client.get("/api/v1/profile", headers=headers_a)).json()["data"]["id"]
        async with aclosing(run_service.user_run_events(user_a_id)) as direct_stream:
            first_event = await asyncio.wait_for(anext(direct_stream), timeout=1.0)
            assert first_event == {"type": "snapshot", "runs": []}

        # 用户 B 的运行不能出现在用户 A 的流中
        await run_to_end(client, f"/api/v1/conversations/{conv_b}/runs", headers=headers_b,
                         json={"action": "send", "content": [{"type": "text", "text": "用户B任务"}]})

        await asyncio.gather(
            run_to_end(client, f"/api/v1/conversations/{conv_a1}/runs", headers=headers_a,
                       json={"action": "send", "content": [{"type": "text", "text": "用户A任务1"}]}),
            run_to_end(client, f"/api/v1/conversations/{conv_a2}/runs", headers=headers_a,
                       json={"action": "send", "content": [{"type": "text", "text": "用户A任务2"}]}),
        )
        await run_service.close()
        response = await asyncio.wait_for(stream_task, timeout=2.0)
        assert response.status_code == 200
        frames = parse_sse(response.text)
        assert frames[0] == ("snapshot", {"type": "snapshot", "runs": []})
        status_events = [payload for name, payload in frames if name == "run_status"]
        assert all(ev["conversation_id"] in {conv_a1, conv_a2} for ev in status_events)
        assert {ev["conversation_id"] for ev in status_events if ev["status"] == "completed"} == {conv_a1, conv_a2}


async def test_user_run_stream_releases_channel_when_subscribe_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Redis 订阅建立失败时清理频道引用并关闭 Pub/Sub 连接。"""
    from app.services.run_stream import UserRunBroadcaster

    state = {"closed": False}

    class _BrokenPubSub:
        async def subscribe(self, channel: str) -> None:
            """模拟订阅建立失败。"""
            raise ConnectionError("redis down")

        async def unsubscribe(self, channel: str) -> None:
            """模拟取消订阅无返回值。"""
            return None

        async def aclose(self) -> None:
            """记录客户端关闭状态。"""
            state["closed"] = True

    class _FakeRedis:
        def pubsub(self) -> _BrokenPubSub:
            """返回总是订阅失败的 Pub/Sub 替身。"""
            return _BrokenPubSub()

    monkeypatch.setattr("app.services.run_stream.get_redis", lambda: _FakeRedis())
    broadcaster = UserRunBroadcaster()
    with pytest.raises(ConnectionError):
        async for _ in broadcaster.subscribe("u", is_closing=lambda: False):
            pass
    assert broadcaster._channel_counts == {} and state["closed"]


async def test_concurrent_new_user_profile_memory_init_and_sync(
    test_engine: Any, temp_roots: tuple[Path, Path],
) -> None:
    """新用户多会话并发初始化与同步学习画像/AGENTS.md 不产生主键冲突或损坏。"""
    from app.models import LearnerProfile, User
    from app.services import profile as profile_service

    _, memory_root = temp_roots
    async with AsyncSession(test_engine, expire_on_commit=False) as session:
        user = User(email="concurrent@example.com", username="Conc", password_hash="unused")
        session.add(user)
        await session.commit()
        user_id = user.id

    async def worker() -> Path:
        """在独立数据库会话中并发初始化并同步同一用户画像记忆文件。"""
        async with AsyncSession(test_engine, expire_on_commit=False) as session:
            path = await profile_service.ensure_memory(session, user_id, memory_root)
            await profile_service.sync_memory_from_disk(session, user_id, memory_root)
            return path

    paths = await asyncio.gather(*(worker() for _ in range(4)))
    assert len(set(paths)) == 1
    assert "学习者基础画像" in paths[0].read_text(encoding="utf-8")
    async with AsyncSession(test_engine, expire_on_commit=False) as session:
        assert await session.get(LearnerProfile, user_id) is not None


async def test_init_context_failure_and_init_cancel_release_session_and_end_sse(
    test_engine: Any, temp_roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验收 1：上下文初始化故障、初始化中取消和服务关闭后，运行落终态、SSE 正常结束且会话立即解锁。"""
    from app.services import profile as profile_service

    real_ensure = profile_service.ensure_memory
    calls = 0

    async def fail_first(*args: Any, **kwargs: Any) -> Path:
        """首次调用模拟磁盘故障，后续恢复正常。"""
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("模拟磁盘只读导致画像初始化失败")
        return await real_ensure(*args, **kwargs)

    monkeypatch.setattr(profile_service, "ensure_memory", fail_first)
    agent = ScriptAgent()
    async with make_test_client(agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1]) as client:
        headers = await login(client)
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]

        # 1) 初始化抛出 OSError：运行标记 failed、active_key 释放、SSE 收到 error+end 并立即结束。
        first = await client.post(
            f"/api/v1/conversations/{conv}/runs",
            headers=headers,
            json={"action": "send", "content": [{"type": "text", "text": "首次触发初始化故障"}]},
        )
        assert first.status_code == 202
        failed_run_id = first.json()["data"]["id"]
        sse_resp = await asyncio.wait_for(
            client.get(f"/api/v1/runs/{failed_run_id}/events", headers=headers),
            timeout=5.0,
        )
        frames = parse_sse(sse_resp.text)
        assert any(name == "error" and "OSError" in data.get("message", "") for name, data in frames)
        async with AsyncSession(test_engine, expire_on_commit=False) as session:
            failed_run = await session.get(AgentRun, failed_run_id)
            assert failed_run is not None
            assert failed_run.status == "failed" and failed_run.active_key is None
        history = (await client.get(f"/api/v1/conversations/{conv}/messages", headers=headers)).json()["data"]
        assert history[-1]["run_id"] == failed_run_id
        assert history[-1]["status"] == "failed" and history[-1]["error"]
        assert history[-1]["content"] == []

        # 2) 同会话立即发送下一条消息，不能出现 ConversationBusyError，且正常完成。
        second = await run_to_end(
            client,
            f"/api/v1/conversations/{conv}/runs",
            headers=headers,
            json={"action": "send", "content": [{"type": "text", "text": "故障恢复后立即续聊"}]},
        )
        assert second.status_code == 200
        assert parse_sse(second.text)[-1][0] == "done"

        # 3) 初始化阻塞期间触发取消：释放占用并正常结束 SSE。
        entered = asyncio.Event()
        gate = asyncio.Event()

        async def block_init(*args: Any, **kwargs: Any) -> Path:
            """阻塞在上下文初始化阶段以验证中途取消。"""
            entered.set()
            await gate.wait()
            return await real_ensure(*args, **kwargs)

        monkeypatch.setattr(profile_service, "ensure_memory", block_init)
        third = await client.post(
            f"/api/v1/conversations/{conv}/runs",
            headers=headers,
            json={"action": "send", "content": [{"type": "text", "text": "初始化中被取消"}]},
        )
        assert third.status_code == 202
        third_id = third.json()["data"]["id"]
        await asyncio.wait_for(entered.wait(), timeout=5.0)
        cancelled = await client.post(f"/api/v1/runs/{third_id}/cancel", headers=headers)
        assert cancelled.json()["data"]["status"] == "cancelled"
        async with AsyncSession(test_engine, expire_on_commit=False) as session:
            third_run = await session.get(AgentRun, third_id)
            assert third_run is not None
            assert third_run.status == "cancelled" and third_run.active_key is None
        sse_third = await asyncio.wait_for(
            client.get(f"/api/v1/runs/{third_id}/events", headers=headers),
            timeout=5.0,
        )
        assert "event: end" in sse_third.text


async def test_shell_process_group_stops_on_cancel_timeout_and_close(
    test_engine: Any, temp_roots: tuple[Path, Path], tmp_path: Path,
) -> None:
    """验收 2：取消、超时与服务关闭后，前台命令及其子进程组全部停止，工作区绝无延迟写入。"""
    from app.agent.runtime.backend import AsyncLocalShellBackend, ProcessTracker

    # (a) 直接验证超时终止进程组（含忽略 SIGTERM 的子进程）
    timeout_dir = tmp_path / "timeout_ws"
    timeout_dir.mkdir()
    tracker = ProcessTracker()
    shell = AsyncLocalShellBackend(
        root_dir=timeout_dir, timeout=1, inherit_env=True, process_tracker=tracker,
    )
    timeout_cmd = (
        "python3 -c \"import pathlib, signal, time; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "pathlib.Path('started.flag').write_text('1'); "
        "time.sleep(1.5); "
        "pathlib.Path('done.flag').write_text('late')\""
    )
    res = await shell.aexecute(timeout_cmd, timeout=1)
    assert res.exit_code == 124
    assert (timeout_dir / "started.flag").exists()
    await asyncio.sleep(1.8)
    assert not (timeout_dir / "done.flag").exists()

    # (b) 验证显式取消终止进程组且不留延迟写入（等待超过原写入时间）
    cancel_cmd = (
        "touch output/started.flag && "
        "(sleep 0.9; echo late > output/done.flag) & wait"
    )
    agent_cancel = CommandAgent(cancel_cmd)
    async with make_test_client(agent=agent_cancel, workspace_root=temp_roots[0], memory_root=temp_roots[1]) as client:
        headers = await login(client)
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        run = (await client.post(
            f"/api/v1/conversations/{conv}/runs",
            headers=headers,
            json={"action": "send", "content": [{"type": "text", "text": "运行长命令"}]},
        )).json()["data"]
        deadline = time.monotonic() + 5.0
        while not list(temp_roots[0].rglob("started.flag")) and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        assert list(temp_roots[0].rglob("started.flag"))
        stopped = await client.post(f"/api/v1/runs/{run['id']}/cancel", headers=headers)
        assert stopped.json()["data"]["status"] == "cancelled"
        await asyncio.sleep(1.2)
        assert not list(temp_roots[0].rglob("done.flag"))

    # (c) 验证服务关闭（close）终止进程组且不留延迟写入
    close_root = tmp_path / "close_ws"
    close_mem = tmp_path / "close_mem"
    close_root.mkdir()
    close_mem.mkdir()
    close_cmd = (
        "touch output/close_started.flag && "
        "(sleep 0.9; echo late > output/close_done.flag) & wait"
    )
    agent_close = CommandAgent(close_cmd)
    async with make_test_client(agent=agent_close, workspace_root=close_root, memory_root=close_mem) as client:
        close_user = await client.post(
            "/api/v1/auth/register",
            json={"username": "Closer", "email": "closer@example.com", "password": "password123"},
        )
        headers_close = {"Authorization": "Bearer " + close_user.json()["data"]["token"]}
        conv = (await client.post("/api/v1/conversations", headers=headers_close)).json()["data"]["id"]
        run = (await client.post(
            f"/api/v1/conversations/{conv}/runs",
            headers=headers_close,
            json={"action": "send", "content": [{"type": "text", "text": "关闭前运行命令"}]},
        )).json()["data"]
        deadline = time.monotonic() + 5.0
        while not list(close_root.rglob("close_started.flag")) and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        assert list(close_root.rglob("close_started.flag"))
        run_service: RunService = client._transport.app.state.run_service
        await run_service.close()
        async with AsyncSession(test_engine, expire_on_commit=False) as session:
            closed_run = await session.get(AgentRun, run["id"])
            assert closed_run is not None
            assert closed_run.status == "interrupted" and closed_run.active_key is None
            answer = await session.get(Message, closed_run.assistant_message_id)
            assert answer is not None and answer.status == "interrupted"
    await asyncio.sleep(1.2)
    assert not list(close_root.rglob("close_done.flag"))


async def test_shell_parent_exits_early_orphan_child_reaped_and_other_session_unaffected(
    test_engine: Any, temp_roots: tuple[Path, Path], tmp_path: Path,
) -> None:
    """回归 2：Shell 启动继承管道的后台子进程后立即退出，取消与超时都能彻底回收该进程组且不影响另一会话。"""
    import os
    import sys
    from app.agent.runtime.backend import AsyncLocalShellBackend, ProcessTracker

    # (a) 超时场景：父 Shell 立即 exit 0，子进程忽略 SIGTERM 并继承输出管道继续运行
    timeout_dir = tmp_path / "orphan_timeout"
    other_dir = tmp_path / "concurrent_other"
    timeout_dir.mkdir()
    other_dir.mkdir()
    tracker_a = ProcessTracker()
    tracker_b = ProcessTracker()
    shell_a = AsyncLocalShellBackend(
        root_dir=timeout_dir, timeout=1, inherit_env=True, process_tracker=tracker_a,
    )
    shell_b = AsyncLocalShellBackend(
        root_dir=other_dir, timeout=5, inherit_env=True, process_tracker=tracker_b,
    )
    orphan_timeout_cmd = (
        f"{sys.executable} -c \""
        "import os, pathlib, signal, time; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "pathlib.Path('child.pid').write_text(str(os.getpid())); "
        "time.sleep(1.5); "
        "pathlib.Path('late.txt').write_text('late')"
        "\" & exit 0"
    )
    other_cmd = (
        f"{sys.executable} -c \""
        "import pathlib, time; time.sleep(0.5); pathlib.Path('other.txt').write_text('alive')\""
    )
    res_a, res_b = await asyncio.gather(
        shell_a.aexecute(orphan_timeout_cmd, timeout=1),
        shell_b.aexecute(other_cmd, timeout=5),
    )
    assert res_a.exit_code == 124
    assert res_b.exit_code == 0 and (other_dir / "other.txt").read_text() == "alive"
    child_pid_timeout = int((timeout_dir / "child.pid").read_text().strip())
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid_timeout, 0)
    await asyncio.sleep(1.7)
    assert not (timeout_dir / "late.txt").exists()

    # (b) 会话级取消场景：会话 A 父 Shell 立即 exit 0 留下继承管道的子进程，会话 B 同步正常运行
    cancel_orphan_cmd = (
        f"{sys.executable} -c \""
        "import os, pathlib, time; "
        "pathlib.Path('output/orphan_child.pid').write_text(str(os.getpid())); "
        "time.sleep(0.8); "
        "pathlib.Path('output/orphan_late.txt').write_text('late')"
        "\" & exit 0"
    )
    other_session_cmd = (
        f"{sys.executable} -c \""
        "import pathlib, time; time.sleep(0.45); pathlib.Path('output/session_b.txt').write_text('ok')\""
    )

    class MultiConvCommandAgent(ScriptAgent):
        """按提问内容在两个会话内分别执行不同真实 Shell 命令。"""

        async def stream_run(
            self,
            messages: list[BaseMessage],
            *,
            principal: ChatPrincipal,
            enable_thinking: bool = False,
            find_attachments: Any = None,
            resolve_attachment: Any = None,
            search_personal_knowledge: Any = None,
            enable_checkpoint: bool = True,
        ) -> AsyncIterator[AgentOutput]:
            """走真实 TutorAgent 与 ProcessTracker 执行 Shell 命令。"""
            from app.agent.roles.tutor import TutorAgent
            from tests.test_file_writing import FileModel

            prompt_text = str(messages[-1].content)
            cmd = cancel_orphan_cmd if "SESSION_A" in prompt_text else other_session_cmd
            with patch("app.agent.roles.tutor.build_chat_model", return_value=FileModel(responses=[
                AIMessage(content="", tool_calls=[{"id": "exec-1", "name": "execute", "args": {"command": cmd}}]),
                AIMessage(content="执行结束"),
            ])):
                tutor = TutorAgent(cfg=settings)
            async for item in tutor.stream_run(
                messages,
                principal=principal,
                enable_thinking=enable_thinking,
                find_attachments=find_attachments,
                resolve_attachment=resolve_attachment,
                enable_checkpoint=enable_checkpoint,
            ):
                yield item

    async with make_test_client(
        agent=MultiConvCommandAgent(), workspace_root=temp_roots[0], memory_root=temp_roots[1],
    ) as client:
        headers = await login(client)
        conv_a = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        conv_b = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        run_a = (await client.post(
            f"/api/v1/conversations/{conv_a}/runs",
            headers=headers,
            json={"action": "send", "content": [{"type": "text", "text": "SESSION_A"}]},
        )).json()["data"]
        run_b = (await client.post(
            f"/api/v1/conversations/{conv_b}/runs",
            headers=headers,
            json={"action": "send", "content": [{"type": "text", "text": "SESSION_B"}]},
        )).json()["data"]

        deadline = time.monotonic() + 5.0
        pid_files: list[Path] = []
        while not pid_files and time.monotonic() < deadline:
            pid_files = list(temp_roots[0].rglob("orphan_child.pid"))
            await asyncio.sleep(0.02)
        assert pid_files
        child_pid_cancel = int(pid_files[0].read_text().strip())
        # 给父 Shell 一点时间完成立即退出（exit 0），确保触发“主进程已退出但子进程仍持管道”的精确时序。
        await asyncio.sleep(0.1)

        stopped = await client.post(f"/api/v1/runs/{run_a['id']}/cancel", headers=headers)
        assert stopped.json()["data"]["status"] == "cancelled"
        assert "active_key" not in stopped.json()["data"]
        async with AsyncSession(test_engine) as saved_session:
            row_a = await saved_session.get(AgentRun, run_a["id"])
            assert row_a is not None and row_a.active_key is None
        with pytest.raises(ProcessLookupError):
            os.kill(child_pid_cancel, 0)

        # 会话 B 继续正常完成并落盘产物。
        sse_b = await client.get(f"/api/v1/runs/{run_b['id']}/events", headers=headers)
        assert "event: done" in sse_b.text
        b_files = list(temp_roots[0].rglob("session_b.txt"))
        assert b_files and b_files[0].read_text() == "ok"

        # 等待超过子进程原定延迟写入时间，确认会话 A 工作区无残留写入。
        await asyncio.sleep(0.9)
        assert not list(temp_roots[0].rglob("orphan_late.txt"))


async def test_cancel_during_event_or_checkpoint_write_preserves_valid_text_and_honors_reset(
    test_engine: Any, temp_roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回归 3：在 Service 写事件或检查点 await 期间取消，保留最后有效正文且重试 reset 的旧分片不得残留。"""
    from langchain_core.messages import HumanMessage, ToolMessage
    from app.agent.harness.context.messages import build_snapshot, load_messages
    from app.agent.runtime.contracts import RunCheckpoint
    from app.models import Conversation

    # (a) 场景 1：客户端已收到正文，在 Service 下一次 _record_event 写库暂停点取消。
    class PauseOnSecondEventAgent(ScriptAgent):
        """先发已送达正文，再发下一事件并在生产端挂起，不产出 RunOutcome。"""

        async def stream_run(
            self,
            messages: list[BaseMessage],
            *,
            principal: ChatPrincipal,
            enable_thinking: bool = False,
            find_attachments: Any = None,
            resolve_attachment: Any = None,
            search_personal_knowledge: Any = None,
            enable_checkpoint: bool = True,
        ) -> AsyncIterator[AgentOutput]:
            """发出首段正文后继续发进度事件。"""
            yield StreamEvent("message", {"text": "已送达客户端的正文", "call_id": "m1"})
            yield StreamEvent("progress", {
                "type": "progress", "agent": "tutor", "call_id": "p1", "phase": "tool",
                "name": "ls", "state": "running", "elapsed_ms": 0,
            })
            await asyncio.Event().wait()

    from app.services import run_stream

    orig_push = run_stream.push_event
    paused_event = asyncio.Event()
    release_event = asyncio.Event()

    async def gated_push_event(
        run_id: str, seq: int, name: str, data: dict[str, Any],
        timeline: list[dict[str, Any]],
    ) -> int:
        """首段正文直推 Redis，随后在下一事件推进前确定性挂起等待取消。"""
        if name == "progress" and data.get("call_id") == "p1":
            paused_event.set()
            await release_event.wait()
        return await orig_push(run_id, seq, name, data, timeline)

    monkeypatch.setattr(run_stream, "push_event", gated_push_event)
    async with make_test_client(
        agent=PauseOnSecondEventAgent(), workspace_root=temp_roots[0], memory_root=temp_roots[1],
    ) as client:
        headers = await login(client)
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        run = (await client.post(
            f"/api/v1/conversations/{conv}/runs",
            headers=headers,
            json={"action": "send", "content": [{"type": "text", "text": "事件写库期取消"}]},
        )).json()["data"]
        await asyncio.wait_for(paused_event.wait(), timeout=5.0)
        # 客户端此时已能从 Redis Stream 读到首段正文。
        entries = await get_redis().xrange(run_events_key(run["id"]))
        assert any(
            fields.get("name") == "message"
            and json.loads(fields.get("data", "{}")).get("text") == "已送达客户端的正文"
            for _, fields in entries
        )
        cancelled = await client.post(f"/api/v1/runs/{run['id']}/cancel", headers=headers)
        assert cancelled.json()["data"]["status"] == "cancelled"
        assert "active_key" not in cancelled.json()["data"]
        async with AsyncSession(test_engine) as saved_session:
            row_run = await saved_session.get(AgentRun, run["id"])
            assert row_run is not None and row_run.active_key is None
        msgs = (await client.get(f"/api/v1/conversations/{conv}/messages", headers=headers)).json()["data"]
        assert msgs[-1]["role"] == "assistant"
        assert msgs[-1]["status"] == "cancelled"
        assert msgs[-1]["content"] == [{"type": "text", "text": "已送达客户端的正文"}]

    monkeypatch.setattr(run_stream, "push_event", orig_push)

    # (b) 场景 2：客户端已收到正文，在 Service _save_checkpoint 写库暂停点取消。
    class PauseOnCheckpointAgent(ScriptAgent):
        """先发正文，再交付已配对工具检查点，生产端尚未交付 RunOutcome。"""

        async def stream_run(
            self,
            messages: list[BaseMessage],
            *,
            principal: ChatPrincipal,
            enable_thinking: bool = False,
            find_attachments: Any = None,
            resolve_attachment: Any = None,
            search_personal_knowledge: Any = None,
            enable_checkpoint: bool = True,
        ) -> AsyncIterator[AgentOutput]:
            """发出正文后交付有效工具检查点。"""
            yield StreamEvent("message", {"text": "检查点前有效正文", "call_id": "m1"})
            cp_msgs = [
                *messages,
                AIMessage(content="检查点前有效正文", tool_calls=[{"id": "t1", "name": "ls", "args": {}}]),
                ToolMessage(content="ok", name="ls", tool_call_id="t1"),
            ]
            yield RunCheckpoint(snapshot=await build_snapshot(cp_msgs))
            await asyncio.Event().wait()

    orig_save_cp = run_stream.save_checkpoint
    cp_paused = asyncio.Event()
    cp_release = asyncio.Event()

    async def gated_save_checkpoint(
        conversation_id: str, user_message_id: int, snapshot: Any, *, ttl_seconds: int,
    ) -> None:
        """在检查点保存 await 点挂起等待取消。"""
        cp_paused.set()
        await cp_release.wait()
        await orig_save_cp(conversation_id, user_message_id, snapshot, ttl_seconds=ttl_seconds)

    monkeypatch.setattr(run_stream, "save_checkpoint", gated_save_checkpoint)
    async with make_test_client(
        agent=PauseOnCheckpointAgent(), workspace_root=temp_roots[0], memory_root=temp_roots[1],
    ) as client:
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        run = (await client.post(
            f"/api/v1/conversations/{conv}/runs",
            headers=headers,
            json={"action": "send", "content": [{"type": "text", "text": "检查点写库期取消"}]},
        )).json()["data"]
        await asyncio.wait_for(cp_paused.wait(), timeout=5.0)
        cancelled = await client.post(f"/api/v1/runs/{run['id']}/cancel", headers=headers)
        assert cancelled.json()["data"]["status"] == "cancelled"
        assert "active_key" not in cancelled.json()["data"]
        async with AsyncSession(test_engine) as saved_session:
            row_run = await saved_session.get(AgentRun, run["id"])
            assert row_run is not None and row_run.active_key is None
        msgs = (await client.get(f"/api/v1/conversations/{conv}/messages", headers=headers)).json()["data"]
        assert msgs[-1]["content"] == [{"type": "text", "text": "检查点前有效正文"}]
        async with AsyncSession(test_engine, expire_on_commit=False) as session:
            conv_row = await session.get(Conversation, conv)
            assert conv_row is not None
            restored = load_messages(conv_row.context_messages)
            assert isinstance(restored[-1], ToolMessage) and restored[-1].tool_call_id == "t1"

    monkeypatch.setattr(run_stream, "save_checkpoint", orig_save_cp)

    # (c) 场景 3：旧分片 → reset → 新分片 → 写库期取消，最终只保存新分片且快照不含旧分片。
    class ResetThenPauseAgent(ScriptAgent):
        """模拟重试撤回旧分片、输出新分片并在下一次写库时挂起。"""

        async def stream_run(
            self,
            messages: list[BaseMessage],
            *,
            principal: ChatPrincipal,
            enable_thinking: bool = False,
            find_attachments: Any = None,
            resolve_attachment: Any = None,
            search_personal_knowledge: Any = None,
            enable_checkpoint: bool = True,
        ) -> AsyncIterator[AgentOutput]:
            """依次发出旧分片、reset、新分片和触发挂起的进度事件。"""
            yield StreamEvent("message", {"text": "旧分片脏文本", "call_id": "attempt-1"})
            yield StreamEvent("message", {"text": "", "call_id": "attempt-1", "reset": True})
            yield StreamEvent("message", {"text": "新分片有效正文", "call_id": "attempt-2"})
            yield StreamEvent("progress", {
                "type": "progress", "agent": "tutor", "call_id": "pause-after-reset",
                "phase": "tool", "name": "ls", "state": "running", "elapsed_ms": 0,
            })
            await asyncio.Event().wait()

    reset_paused = asyncio.Event()
    reset_release = asyncio.Event()

    async def gated_reset_push(
        run_id: str, seq: int, name: str, data: dict[str, Any],
        timeline: list[dict[str, Any]],
    ) -> int:
        """放行消息分片，在新分片之后的进度写流点挂起等待取消。"""
        if name == "progress" and data.get("call_id") == "pause-after-reset":
            reset_paused.set()
            await reset_release.wait()
        return await orig_push(run_id, seq, name, data, timeline)

    monkeypatch.setattr(run_stream, "push_event", gated_reset_push)
    async with make_test_client(
        agent=ResetThenPauseAgent(), workspace_root=temp_roots[0], memory_root=temp_roots[1],
    ) as client:
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        run = (await client.post(
            f"/api/v1/conversations/{conv}/runs",
            headers=headers,
            json={"action": "send", "content": [{"type": "text", "text": "验证 reset 后取消"}]},
        )).json()["data"]
        await asyncio.wait_for(reset_paused.wait(), timeout=5.0)
        cancelled = await client.post(f"/api/v1/runs/{run['id']}/cancel", headers=headers)
        assert cancelled.json()["data"]["status"] == "cancelled"
        assert "active_key" not in cancelled.json()["data"]
        async with AsyncSession(test_engine) as saved_session:
            row_run = await saved_session.get(AgentRun, run["id"])
            assert row_run is not None and row_run.active_key is None
        msgs = (await client.get(f"/api/v1/conversations/{conv}/messages", headers=headers)).json()["data"]
        assert msgs[-1]["content"] == [{"type": "text", "text": "新分片有效正文"}]
        assert "旧分片脏文本" not in msgs[-1]["content"][0]["text"]
        async with AsyncSession(test_engine, expire_on_commit=False) as session:
            conv_row = await session.get(Conversation, conv)
            assert conv_row is not None
            assert "旧分片脏文本" not in str(conv_row.context_messages)


async def test_redis_checkpoint_zero_midrun_mysql_writes_and_resume_skips_completed_tools(
    test_engine: Any, temp_roots: tuple[Path, Path],
) -> None:
    """运行中工作记忆仅写 Redis（零 MySQL 中间写入），失败后 action=resume 从断点恢复并跳过前序工具。"""
    from langchain_core.messages import ToolMessage
    from app.agent.harness.context.messages import build_snapshot
    from app.agent.runtime.contracts import RunCheckpoint
    from app.models import Conversation

    class ResumableAgent(ScriptAgent):
        """首次调用执行 tool-1 并写入断点后在等待信号后失败，续跑时断言已保留 tool-1 直接完成。"""

        def __init__(self) -> None:
            """初始化断点同步信号与工具执行计数。"""
            super().__init__()
            self.tool1_runs = 0
            self.checkpoint_saved = asyncio.Event()
            self.continue_to_fail = asyncio.Event()

        async def stream_run(
            self,
            messages: list[BaseMessage],
            *,
            principal: ChatPrincipal,
            enable_thinking: bool = False,
            find_attachments: Any = None,
            resolve_attachment: Any = None,
            search_personal_knowledge: Any = None,
            enable_checkpoint: bool = True,
        ) -> AsyncIterator[AgentOutput]:
            """首次调用产出工具进度与断点，续跑调用直接基于前序工具结果产出最终回答。"""
            self.inputs.append(list(messages))
            has_tool1 = any(isinstance(m, ToolMessage) and m.tool_call_id == "t1" for m in messages)
            if not has_tool1:
                self.tool1_runs += 1
                yield StreamEvent("progress", {
                    "type": "progress", "agent": "tutor", "phase": "tool", "name": "search_knowledge",
                    "call_id": "t1", "state": "running", "elapsed_ms": 0, "args": {"query": "408"},
                })
                yield StreamEvent("progress", {
                    "type": "progress", "agent": "tutor", "phase": "tool", "name": "search_knowledge",
                    "call_id": "t1", "state": "completed", "elapsed_ms": 15, "result": "检索到 2 篇资料",
                })
                cp_msgs = [
                    *messages,
                    AIMessage(content="", tool_calls=[{"id": "t1", "name": "search_knowledge", "args": {"query": "408"}}]),
                    ToolMessage(content="408 重点资料", name="search_knowledge", tool_call_id="t1"),
                ]
                yield RunCheckpoint(snapshot=await build_snapshot(cp_msgs))
                self.checkpoint_saved.set()
                await self.continue_to_fail.wait()
                yield RunOutcome(
                    status="failed",
                    error="上游临时中断",
                    retryable=True,
                    snapshot=await build_snapshot(cp_msgs),
                )
                return

            final = AIMessage(content="断点续跑最终回答")
            yield StreamEvent("message", {"text": "断点续跑最终回答", "call_id": "m-resume"})
            yield RunOutcome(
                status=STATUS_COMPLETED,
                final_message=final,
                snapshot=await build_snapshot([*messages, final]),
            )

    agent = ResumableAgent()
    async with make_test_client(agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1]) as client:
        headers = await login(client)
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        started = await client.post(
            f"/api/v1/conversations/{conv}/runs",
            headers=headers,
            json={"action": "send", "content": [{"type": "text", "text": "整理 408 笔记"}]},
        )
        assert started.status_code == 202
        first_run_id = started.json()["data"]["id"]

        await asyncio.wait_for(agent.checkpoint_saved.wait(), timeout=5.0)
        # 给事件循环一拍确保 _save_checkpoint 写完 Redis
        await asyncio.sleep(0.05)

        redis = get_redis()
        # 1) 验证运行中 Redis 热断点已写入，且 MySQL context_messages 仍为零写入。
        raw_ckpt = await redis.get(run_checkpoint_key(conv))
        assert raw_ckpt is not None and "408 重点资料" in raw_ckpt
        async with AsyncSession(test_engine) as session:
            mid_conv = await session.get(Conversation, conv)
            assert mid_conv is not None and mid_conv.context_messages == []

        # 2) 放行至失败终态，校验 MySQL 终态保底断点与 Redis 热断点均保留。
        agent.continue_to_fail.set()
        first_sse = await client.get(f"/api/v1/runs/{first_run_id}/events", headers=headers)
        assert any(name == "error" for name, _ in parse_sse(first_sse.text))
        async with AsyncSession(test_engine) as session:
            failed_conv = await session.get(Conversation, conv)
            assert failed_conv is not None and failed_conv.checkpoint_user_message_id is not None

        # 3) 发起 action=resume：直接复用前序工具断点，tool1 不被重复执行。
        resumed_sse = await run_to_end(
            client,
            f"/api/v1/conversations/{conv}/runs",
            headers=headers,
            json={"action": "resume", "enable_thinking": False},
        )
        assert resumed_sse.status_code == 200
        resume_frames = parse_sse(resumed_sse.text)
        assert resume_frames[-1][0] == "done" and resume_frames[-1][1]["status"] == "completed"
        assert any(
            name == "progress" and "已从断点恢复，继续执行（保留前序 1 次工具结果）" in data.get("detail", "")
            for name, data in resume_frames
        )
        assert agent.tool1_runs == 1
        assert any(isinstance(m, ToolMessage) and m.tool_call_id == "t1" for m in agent.inputs[-1])

        # 4) 完成后旧失败占位回答被替换，Redis 断点清理，且再次 resume 返回 400。
        history = (await client.get(f"/api/v1/conversations/{conv}/messages", headers=headers)).json()["data"]
        assert len(history) == 2 and history[-1]["status"] == "completed"
        assert history[-1]["content"] == [{"type": "text", "text": "断点续跑最终回答"}]
        assert await redis.get(run_checkpoint_key(conv)) is None
        async with AsyncSession(test_engine) as session:
            done_conv = await session.get(Conversation, conv)
            assert done_conv is not None and done_conv.checkpoint_user_message_id is None
        rejected = await client.post(
            f"/api/v1/conversations/{conv}/runs",
            headers=headers,
            json={"action": "resume"},
        )
        assert rejected.status_code == 400 and "已完成" in rejected.json()["message"]


async def test_corrupted_redis_checkpoint_falls_back_to_mysql_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Redis 热断点消息结构损坏时回退 MySQL 终态快照，不直接中断续跑。"""
    from langchain_core.messages import HumanMessage
    from app.agent.harness.context.messages import dump_messages
    from app.services import run_stream as run_stream_mod
    from app.services.runs import RunService, _LoadedRun

    agent = ScriptAgent()
    service = RunService(agent=agent)
    memory_path = tmp_path / "AGENTS.md"
    memory_path.write_text("memory", encoding="utf-8")
    loaded = _LoadedRun(
        run_id="run-resume",
        user_id="u",
        conversation_id="c",
        user_message_id=1,
        user_content=[{"type": "text", "text": "继续"}],
        action="resume",
        enable_thinking=False,
        input_context=[],
        resumable_context=dump_messages([HumanMessage(content="历史断点")]),
        current_attachments={},
        principal=ChatPrincipal("u", "c", tmp_path / "ws", tmp_path),
        memory_path=memory_path,
        memory_before=memory_path.stat(),
    )

    async def broken_checkpoint(conversation_id: str, user_message_id: int) -> dict[str, Any]:
        """返回消息结构损坏的 Redis 断点。"""
        return {"user_message_id": user_message_id, "messages": [{"type": "human"}]}

    monkeypatch.setattr(run_stream_mod, "load_checkpoint", broken_checkpoint)
    messages, source = await service._prepare_initial_messages(loaded)
    assert source == "mysql" and str(messages[0].content) == "历史断点"


async def test_cold_sse_replay_from_timeline_after_redis_expiry(
    test_engine: Any, temp_roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """24h 后 Redis 事件流过期，订阅已终结运行自动从 AgentRun.timeline 冷回放完整事件与终态。"""
    agent = ScriptAgent()
    async with make_test_client(agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1]) as client:
        headers = await login(client)
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        started = await client.post(
            f"/api/v1/conversations/{conv}/runs",
            headers=headers,
            json={"action": "send", "content": [{"type": "text", "text": "测试冷回放"}]},
        )
        run_id = started.json()["data"]["id"]
        hot_resp = await client.get(f"/api/v1/runs/{run_id}/events", headers=headers)
        assert parse_sse(hot_resp.text)[-1][0] == "done"

        # 模拟 24h 后 Redis Key 过期被删除
        await get_redis().delete(run_events_key(run_id))

        cold_resp = await client.get(f"/api/v1/runs/{run_id}/events", headers=headers)
        assert cold_resp.status_code == 200
        cold_frames = parse_sse(cold_resp.text)
        assert any(name == "progress" and data.get("name") == "write_file" and data.get("state") == "completed" for name, data in cold_frames)
        assert any(name == "message" and data.get("text") == "完整回答" for name, data in cold_frames)
        assert cold_frames[-1][0] == "done" and cold_frames[-1][1]["status"] == "completed"
        assert "event: end" in cold_resp.text

        # 鉴权时仍在运行，开始读取时热流已过期，也应得到相同的持久化结果。
        service = client._transport.app.state.run_service
        monkeypatch.setattr("app.services.run_stream.STREAM_READ_BLOCK_MS", 1)
        queued = RunResp.model_validate(started.json()["data"])
        replay = [item async for item in service.events(queued, 0)]
        assert [name for _, name, _ in replay] == [name for name, _ in cold_frames] + ["end"]
        assert replay[-1][2]["message_id"] == cold_frames[-1][1]["message_id"]
        resumed = [item async for item in service.events(queued, 3)]
        assert [name for _, name, _ in resumed] == ["end"]


async def test_publish_failure_after_commit_keeps_saved_result(
    test_engine: Any, temp_roots: tuple[Path, Path],
) -> None:
    """终态通知失败后仍可读取已保存的答案，并且不会再次进入异常归档事务。"""
    agent = ScriptAgent()
    agent.release = asyncio.Event()
    async with make_test_client(agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1]) as client:
        headers = await login(client)
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        started = await client.post(
            f"/api/v1/conversations/{conv}/runs", headers=headers,
            json={"action": "send", "content": [{"type": "text", "text": "测试通知失败"}]},
        )
        run_id = started.json()["data"]["id"]
        service = client._transport.app.state.run_service
        await asyncio.wait_for(agent.started.wait(), timeout=5)
        task = service._tasks[run_id]
        with (
            patch.object(get_redis(), "pipeline", side_effect=ConnectionError("redis offline")),
            patch.object(service, "finish_run", wraps=service.finish_run) as recovery,
        ):
            agent.release.set()
            await asyncio.wait_for(task, timeout=5)
            recovery.assert_not_awaited()

        saved = (await client.get(f"/api/v1/runs/{run_id}", headers=headers)).json()["data"]
        assert saved["status"] == "completed" and saved["assistant_message_id"] is not None
        messages = (await client.get(f"/api/v1/conversations/{conv}/messages", headers=headers)).json()["data"]
        assert messages[-1]["id"] == saved["assistant_message_id"]


async def test_redis_blocking_read_timeout_covers_stream_window() -> None:
    """实时事件流的阻塞 XREAD 窗口必须小于客户端读超时，空闲等待不得被误判为超时。"""
    from app.core.redis import STREAM_READ_BLOCK_MS

    kwargs = get_redis().connection_pool.connection_kwargs
    assert kwargs["socket_timeout"] * 1000 > STREAM_READ_BLOCK_MS

async def test_done_and_cold_replay_query_model_gate_usage(
    test_engine: Any, temp_roots: tuple[Path, Path],
) -> None:
    """热流 done 与 Redis 过期后的冷回放都按 run_id 查询网关 RunUsage，不读本地持久化字段。"""
    from app.agent.runtime.model_gate import get_default_model_runtime
    from tests.token_support import FakeTokenClient

    runtime = get_default_model_runtime()
    token_client = runtime.client
    assert isinstance(token_client, FakeTokenClient)
    usage_summary = {
        "model_calls": 2, "pending_calls": 0, "unknown_calls": 0,
        "input_tokens": 30, "output_tokens": 8, "total_tokens": 38,
        "cached_tokens": 2, "complete": True, "usage_source": "provider",
    }
    token_client.default_usage = usage_summary
    agent = ScriptAgent()
    async with make_test_client(agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1]) as client:
        headers = await login(client)
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        accepted = await client.post(
            f"/api/v1/conversations/{conv}/runs", headers=headers,
            json={"action": "send", "content": [{"type": "text", "text": "冷回放用量"}]},
        )
        run_id = accepted.json()["data"]["id"]
        hot = parse_sse((await client.get(f"/api/v1/runs/{run_id}/events", headers=headers)).text)
        hot_done = next(data for name, data in hot if name == "done")
        assert hot_done["total_tokens"] == 38 and hot_done["usage_source"] == "provider"
        assert any(
            record["method"] == "run_usage" and record["run_id"] == run_id
            for record in token_client.requests
        )
        token_client.requests.clear()
        await get_redis().delete(run_events_key(run_id))
        cold = parse_sse((await client.get(f"/api/v1/runs/{run_id}/events", headers=headers)).text)
        cold_done = next(data for name, data in cold if name == "done")
        assert cold_done["total_tokens"] == 38
        assert cold_done["cached_tokens"] == 2 and cold_done["model_calls"] == 2
        assert cold_done["usage_complete"] is True
        assert any(
            record["method"] == "run_usage" and record["run_id"] == run_id
            for record in token_client.requests
        )
