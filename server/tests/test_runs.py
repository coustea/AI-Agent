"""通用长任务的真实子进程、运行生命周期与事件恢复验证。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from langchain_core.messages import AIMessage
from sqlalchemy.dialects import mysql
from sqlalchemy.exc import IntegrityError
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.chat import service as service_module
from app.chat.context import PreparedTurn
from app.chat.schemas import RunResult, AgentEvent
from app.chat.service import AgentUnavailableError, ChatService, buffer_event
from app.chat.workspace import WorkspaceBackend
from app.models import AgentRun, CommandExecution, RunEvent
from tests.conftest import make_test_client
from tests.test_chat_api_sse import ScriptAgent, login, parse_sse


class CommandAgent:
    """脚本决策替身，通过真实 Bash 记录等待期间的推理次数。"""

    enabled = True

    def __init__(self, command: str) -> None:
        """保存命令及外部可观察的运行状态。"""
        self.command = command
        self.calls = 0
        self.started = asyncio.Event()

    async def stream_run(
        self, prepared: PreparedTurn, result: RunResult, backend: WorkspaceBackend,
    ) -> AsyncIterator[AgentEvent]:
        """先执行命令，再模拟一次最终决策，等待期间不增加计数。"""
        self.calls += 1
        result.context_messages = list(prepared.messages)
        self.started.set()
        response = await backend.aexecute(self.command)
        assert response.exit_code == 0
        self.calls += 1
        result.final_message = AIMessage(content="已验证执行完成")
        yield "message", {"text": "已验证执行完成", "call_id": "m2"}


async def test_run_deadline_reports_task_timeout_and_keeps_completed_files(
    test_engine: Any, temp_roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """整轮达到时限时发布准确终态，并保留超时前已提交的文件。"""
    cfg = service_module.settings
    monkeypatch.setattr(service_module, "settings", replace(cfg, agent=replace(cfg.agent, execution=replace(cfg.agent.execution, run_timeout=0.3))))
    agent = ScriptAgent()
    agent.release = asyncio.Event()
    async with make_test_client(agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1]) as client:
        headers = await login(client)
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        accepted = await client.post(
            f"/api/v1/conversations/{conv}/runs", headers=headers, json={"content": "生成文件后等待"},
        )
        run_id = accepted.json()["data"]["id"]
        events = parse_sse((await client.get(f"/api/v1/runs/{run_id}/events", headers=headers)).text)
        error = next(data["message"] for name, data in events if name == "error")
        assert "本轮任务超过 0.3 秒时限" in error
        assert events[-1][1]["status"] == "failed"
        assert next(temp_roots[0].rglob("output/demo.md")).read_text().startswith("# Demo")
        run = (await client.get(f"/api/v1/runs/{run_id}", headers=headers)).json()["data"]
        assert run["status"] == "failed" and run["error"] == error


async def test_run_passes_configured_environment_to_shell(
    test_engine: Any, temp_roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """经 HTTP 启动的实际任务使用部署配置的变量和宿主 HOME，不继承未知凭据。"""
    host_home = temp_roots[0].parent / "host-home"
    host_home.mkdir()
    monkeypatch.setenv("HOME", str(host_home))
    monkeypatch.setenv("TOOLCHAIN_ROOT", "/deployed/toolchain")
    monkeypatch.setenv("SERVICE_ONLY_SECRET", "do-not-leak")
    cfg = service_module.settings
    monkeypatch.setattr(service_module, "settings", replace(
        cfg, agent=replace(
            cfg.agent,
            execution=replace(cfg.agent.execution, shell_env_passthrough=["TOOLCHAIN_ROOT"]),
        ),
    ))
    agent = CommandAgent(
        'test "$TOOLCHAIN_ROOT" = /deployed/toolchain && '
        'test -z "${SERVICE_ONLY_SECRET+x}" && '
        'printf "%s" "$HOME" > output/home.txt',
    )
    async with make_test_client(agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1]) as client:
        headers = await login(client)
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        accepted = await client.post(
            f"/api/v1/conversations/{conv}/runs", headers=headers, json={"content": "复用环境"},
        )
        assert accepted.status_code == 202
        events = parse_sse((await client.get(
            f"/api/v1/runs/{accepted.json()['data']['id']}/events", headers=headers,
        )).text)
        assert events[-1][0] == "done"
        output = next(temp_roots[0].rglob("output/home.txt"))
        assert output.read_text() == str(host_home)
        assert not (output.parent.parent / ".home").exists()


async def test_http_disconnect_replay_logs_and_ownership(
    test_engine: Any, temp_roots: tuple[Path, Path],
) -> None:
    """真实 HTTP 订阅取消不停止命令；重连按游标补发且禁止越权。"""
    agent = CommandAgent("printf 'START\\n'; sleep .5; printf 'END\\n'")
    async with make_test_client(agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1]) as client:
        headers = await login(client)
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        accepted = await client.post(f"/api/v1/conversations/{conv}/runs", headers=headers, json={"content": "长任务"})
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
        execution = next(data for name, data in events if name == "execution")
        logs = (await client.get(f"/api/v1/executions/{execution['id']}/logs", headers=headers)).json()["data"]
        assert logs["output"] == "START\nEND\n" and logs["status"] == "completed"
        tail = (await client.get(f"/api/v1/executions/{execution['id']}/logs?offset=6", headers=headers)).json()["data"]
        assert tail["output"] == "END\n" and tail["offset"] == 10
        other = await client.post("/api/v1/auth/register", json={"username": "Other", "email": "other@example.com", "password": "password123"})
        other_headers = {"Authorization": "Bearer " + other.json()["data"]["token"]}
        for url in [f"/api/v1/runs/{run_id}", f"/api/v1/runs/{run_id}/events", f"/api/v1/executions/{execution['id']}/logs"]:
            assert (await client.get(url, headers=other_headers)).status_code == 404
        assert (await client.post(f"/api/v1/conversations/{conv}/messages", headers=headers, json={"content": "旧接口"})).status_code == 405


async def test_cancel_kills_child_and_waits_before_release(
    test_engine: Any, temp_roots: tuple[Path, Path],
) -> None:
    """显式停止等待进程组清理，子进程不能在返回后继续写入。"""
    agent = CommandAgent("(sleep .5; echo escaped > output/escaped.txt) & wait")
    async with make_test_client(agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1]) as client:
        headers = await login(client)
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        run = (await client.post(f"/api/v1/conversations/{conv}/runs", headers=headers, json={"content": "执行"})).json()["data"]
        await agent.started.wait()
        await asyncio.sleep(.1)
        for _ in range(2):
            stopped = await client.post(f"/api/v1/runs/{run['id']}/cancel", headers=headers)
            assert stopped.json()["data"]["status"] == "cancelled"
        await asyncio.sleep(.55)
        assert not list(temp_roots[0].rglob("escaped.txt"))
        async with AsyncSession(test_engine, expire_on_commit=False) as session:
            executions = (await session.exec(select(CommandExecution))).all()
            assert len(executions) == 1 and executions[0].status == "cancelled"


async def test_restart_marks_unfinished_and_does_not_reexecute(
    test_engine: Any, temp_roots: tuple[Path, Path],
) -> None:
    """重启仅结束遗留状态，不重放未知副作用；已完成记录保持不变。"""
    async with AsyncSession(test_engine, expire_on_commit=False) as session:
        pending = AgentRun(user_id="u", conversation_id="c", active_key="c", status="running")
        done = AgentRun(user_id="u", conversation_id="d", status="completed")
        session.add_all([pending, done])
        session.add(CommandExecution(id="e", run_id=pending.id, command="echo never", status="running"))
        await session.commit()
    agent = CommandAgent("false")
    service = ChatService(agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1])
    await service.start()
    async with AsyncSession(test_engine, expire_on_commit=False) as session:
        restored = await session.get(AgentRun, pending.id)
        assert restored.status == "interrupted" and restored.active_key is None
        assert (await session.get(AgentRun, done.id)).status == "completed"
        assert (await session.get(CommandExecution, "e")).status == "interrupted"
        events = (await session.exec(select(RunEvent).where(RunEvent.run_id == pending.id))).all()
        assert len(events) == 1 and events[0].data["status"] == "interrupted"
    assert agent.calls == 0


async def test_terminal_run_cannot_be_overwritten(
    test_engine: Any, temp_roots: tuple[Path, Path],
) -> None:
    """完成后的取消和重复收尾不能修改终态或追加矛盾事件。"""
    from app.chat import repo

    service = ChatService(agent=ScriptAgent(), workspace_root=temp_roots[0], memory_root=temp_roots[1])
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
    from app.chat import repo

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
    from app.chat import repo

    service = ChatService(agent=ScriptAgent(), workspace_root=temp_roots[0], memory_root=temp_roots[1])
    async with AsyncSession(test_engine, expire_on_commit=False) as session:
        conv = await repo.create_conversation(session, "u")
        await session.commit()
        run = await service.start_run(session, user_id="u", conversation_id=conv.id, question="测试", attachment_ids=[], enable_thinking=False)
        assert (await service.cancel_run("u", run.id)).active_key is None
        from app.models import Message
        async with AsyncSession(test_engine) as saved_session:
            questions = (await saved_session.exec(select(Message).where(Message.conversation_id == conv.id, Message.role == "user"))).all()
            assert len(questions) == 1 and questions[0].content == "测试"
        run = await service.start_run(session, user_id="u", conversation_id=conv.id, question="再次", attachment_ids=[], enable_thinking=False)
        await service.close()
        assert (await service.get_run("u", run.id)).status == "interrupted"


async def test_shutdown_during_submission_does_not_start_a_late_task(
    db_session: AsyncSession, test_engine: Any, temp_roots: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """提交事务期间发生服务关闭，持久化的运行必须中断且不能启动后台任务。"""
    from app.chat import repo

    agent = ScriptAgent()
    service = ChatService(agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1])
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
                                question="提交与关闭竞争", attachment_ids=[], enable_thinking=False)
    assert not service._tasks and not agent.started.is_set()
    async with AsyncSession(test_engine) as session:
        run = (await session.exec(select(AgentRun))).one()
        assert run.status == "interrupted" and run.active_key is None


async def test_unrelated_integrity_error_is_not_reported_as_busy(
    db_session: AsyncSession, temp_roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """只有真实会话占用才能返回冲突，其余数据库约束错误必须保留根因。"""
    from app.chat import repo

    service = ChatService(agent=ScriptAgent(), workspace_root=temp_roots[0], memory_root=temp_roots[1])
    conversation = await repo.create_conversation(db_session, "u")
    await db_session.commit()
    error = IntegrityError("INSERT message", {}, ValueError("unrelated constraint"))

    async def fail_save(*args: Any, **kwargs: Any) -> None:
        """模拟用户消息的约束失败，事务中没有其他活动运行。"""
        raise error

    monkeypatch.setattr(repo, "save_user_turn", fail_save)
    with pytest.raises(IntegrityError) as caught:
        await service.start_run(db_session, user_id="u", conversation_id=conversation.id,
                                question="约束错误", attachment_ids=[], enable_thinking=False)
    assert caught.value is error and not service._tasks


async def test_full_log_survives_bounded_summary_and_utf8_windows(
    test_engine: Any, temp_roots: tuple[Path, Path],
) -> None:
    """模型输出有界，完整日志分页不丢内容且不破坏跨窗口中文。"""
    agent = CommandAgent("python3 -c \"print('中' * 100000)\"")
    async with make_test_client(agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1]) as client:
        headers = await login(client)
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        run = (await client.post(f"/api/v1/conversations/{conv}/runs", headers=headers, json={"content": "输出日志"})).json()["data"]
        events = parse_sse((await client.get(f"/api/v1/runs/{run['id']}/events", headers=headers)).text)
        execution = next(data for name, data in events if name == "execution")
        offset, output = 0, ""
        for _ in range(10):
            page = (await client.get(f"/api/v1/executions/{execution['id']}/logs?offset={offset}", headers=headers)).json()["data"]
            output += page["output"]
            if page["offset"] == offset:
                break
            offset = page["offset"]
        assert output == "中" * 100000 + "\n" and offset == 300001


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
