"""新运行主干：Agent 输出落盘、取消续跑、并发约束与事件补偿。"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any

import pytest
from langchain_core.messages import AIMessage, ToolMessage

from app.agent.execution.contracts import (
    LiveEvent,
    PersistMessage,
    RunResult,
)
from app.core.config import settings
from app.core.database import readonly_session, session_scope
from app.models import Message, User
from app.repositories import chat as repo
from app.services.runs import RunService
from app.schemas.chat import SendRunReq, RegenerateRunReq, ResumeRunReq
from tests.token_support import make_runtime
from sqlmodel import select


class ScriptedAgent:
    """按测试脚本产出 AgentOutput，并记录收到的模型上下文。"""

    def __init__(self, cfg: Any, script: Any) -> None:
        self.cfg = cfg
        self.enabled = True
        self._script = script
        self.seen_messages: list[Any] = []

    async def stream_run(self, messages: list[Any], **kwargs: Any):
        self.seen_messages.append(messages)
        self.seen_kwargs = kwargs
        async for item in self._script(messages, kwargs):
            yield item


def cfg_for(roots: tuple[Any, Any]):
    return replace(
        settings,
        chat_workspace_dir=roots[0],
        memory_dir=roots[1],
        personal_kb_dir=roots[0] / "kb",
    )


async def wait_terminal(run_id: str, timeout: float = 5.0) -> str:
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        async with readonly_session() as session:
            run = await session.get(repo.AgentRun, run_id)
            if run is not None and run.active_key is None:
                return run.status
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("run did not finish")
        await asyncio.sleep(0.02)




async def new_conversation(user_id: str = "u1") -> str:
    """创建测试账号与会话；新账号不会初始化学习画像。"""
    async with session_scope() as session:
        session.add(User(id=user_id, email=f"{user_id}@example.com", username=user_id, password_hash="x"))
        conv = await repo.create_conversation(session, user_id)
        await session.flush()
        return conv.id

async def fake_runtime(_user_id: str) -> Any:
    """脚本 Agent 不调用模型，运行时只需满足服务传递与消息构建分流。"""
    return make_runtime(model="test/model")


@pytest.mark.asyncio
async def test_thinking_live_but_not_persisted(test_engine: Any, temp_roots: Any) -> None:
    async def script(messages: list[Any], kwargs: Any):
        yield LiveEvent("thinking", {"text": "internal reasoning", "call_id": "m1"})
        yield LiveEvent("message", {"text": "answer", "call_id": "m1"})
        yield PersistMessage(AIMessage(
            content=[{"type": "thinking", "thinking": "secret"}, {"type": "text", "text": "answer"}],
        ))
        yield RunResult("completed")

    agent = ScriptedAgent(cfg_for(temp_roots), script)
    service = RunService(agent=agent, runtime_for=fake_runtime)
    conv_id = await new_conversation()
    run = await service.start_run(
        user_id="u1", conversation_id=conv_id,
        payload=SendRunReq(
            action="send",
            content=[{"type": "text", "text": "hello"}],
            reasoning="max",
        ),
    )
    assert await wait_terminal(run.id) == "completed"
    assert agent.seen_kwargs["reasoning"] == "max"
    async with readonly_session() as session:
        rows = list((await session.exec(
            select(Message).where(Message.conversation_id == conv_id).order_by(Message.id)
        )).all())
    assert [(row.role, row.content) for row in rows] == [
        ("user", "hello"), ("assistant", "answer"),
    ]
    assert "secret" not in rows[1].content


@pytest.mark.asyncio
async def test_latest_attachment_inline_history_reference(temp_roots: Any) -> None:
    from app.services.runs import _ordered_user_blocks, extract_clean_text

    assert extract_clean_text("  纯文本正文  ") == "纯文本正文"
    assert extract_clean_text(str(AIMessage(content=[
        {"type": "thinking", "thinking": "x"}, {"type": "text", "text": "ok"},
    ]).text)) == "ok"
    from app.repositories.chat import StoredMessage

    stored = StoredMessage(
        id=1, role="user", content="hello", attachments=({"block_index": 2, "text_offset": 5, "attachment_id": "a"},),
        tool_calls=(), tool_call_id="", tool_name="", status="completed",
    )
    assert _ordered_user_blocks(stored) == [
        {"type": "text", "text": "hello"}, {"type": "file", "attachment_id": "a"},
    ]


@pytest.mark.asyncio
async def test_memory_hub_replays_after_sequence_and_closes(test_engine: Any) -> None:
    """进程内通道按整数序号重放事件，收到结束帧后退出。"""
    from app.services.runs import RunStreamHub

    hub = RunStreamHub()
    hub.open_run("r1")
    hub.publish_event("r1", "message", {"n": 1})
    hub.publish_event("r1", "message", {"n": 2})

    async def collect() -> list[Any]:
        channel = hub.channel("r1")
        assert channel is not None
        return [event async for event in channel.subscribe(1)]

    task = asyncio.create_task(collect())
    await asyncio.sleep(0)
    hub.publish_event("r1", "end", {"status": "completed"})
    hub.close_run("r1")
    events = await asyncio.wait_for(task, timeout=1)
    assert [(event.seq, event.name) for event in events] == [
        (2, "message"), (3, "end"),
    ]


@pytest.mark.asyncio
async def test_memory_hub_user_status_stream_snapshot_and_close() -> None:
    """用户状态流先发数据库快照，再接收实时状态，服务关闭时退出。"""
    from app.services.runs import RunStreamHub

    async def load_snapshot() -> dict[str, Any]:
        return {"type": "snapshot", "runs": []}

    hub = RunStreamHub()
    stream = hub.subscribe_user("u1", load_snapshot=load_snapshot)
    try:
        assert await anext(stream) == {"type": "snapshot", "runs": []}
        hub.broadcast_status("u1", {"type": "run_status", "run_id": "r1"})
        assert await anext(stream) == {"type": "run_status", "run_id": "r1"}
        hub.close()
        with pytest.raises(StopAsyncIteration):
            await anext(stream)
    finally:
        await stream.aclose()


@pytest.mark.asyncio
async def test_cancel_waits_and_preserves_completed_tool_chain(test_engine: Any, temp_roots: Any) -> None:
    gate = asyncio.Event()

    async def script(messages: list[Any], kwargs: Any):
        ai = AIMessage(content="", tool_calls=[{"id": "c1", "name": "read_file", "args": {}, "type": "tool_call"}])
        yield PersistMessage(ai)
        yield PersistMessage(ToolMessage(content="result", tool_call_id="c1", name="read_file"))
        yield LiveEvent("message", {"text": "partial ", "call_id": "m2"})
        await gate.wait()
        yield RunResult("cancelled")

    agent = ScriptedAgent(cfg_for(temp_roots), script)
    service = RunService(agent=agent, runtime_for=fake_runtime)
    conv_id = await new_conversation()
    run = await service.start_run(
        user_id="u1", conversation_id=conv_id,
        payload=SendRunReq(action="send", content=[{"type": "text", "text": "q"}], reasoning="off"),
    )
    if not gate.is_set():
        await asyncio.sleep(0.05)
        resp = await service.cancel_run("u1", run.id)
        assert resp.status == "cancelled"
    async with readonly_session() as session:
        rows = list((await session.exec(
            select(Message).where(Message.conversation_id == conv_id).order_by(Message.id)
        )).all())
    assert [row.role for row in rows] == ["user", "assistant", "tool", "assistant"]
    assert rows[1].tool_calls[0]["id"] == "c1"
    assert rows[3].content.startswith("partial")
    assert "cancelled" in rows[3].status


@pytest.mark.asyncio
async def test_resume_repairs_tool_pairing_only_in_memory(test_engine: Any, temp_roots: Any) -> None:
    from deepagents.middleware.patch_tool_calls import PatchToolCallsMiddleware
    phase = {"value": 1}

    async def script(messages: list[Any], kwargs: Any):
        if phase["value"] == 1:
            yield PersistMessage(AIMessage(content="", tool_calls=[{
                "id": "c1", "name": "read_file", "args": {}, "type": "tool_call",
            }]))
            await asyncio.Event().wait()
        # 服务层只还原数据库事实；真实图中由框架中间件在模型请求前补齐未完成调用。
        patched = PatchToolCallsMiddleware().before_agent({"messages": messages}, None)
        assert patched is not None
        repaired = patched["messages"]
        assert isinstance(repaired[-1], ToolMessage)
        assert repaired[-1].tool_call_id == "c1"
        assert "did not complete" in str(repaired[-1].text)
        yield PersistMessage(AIMessage(content="继续完成"))
        yield RunResult("completed")

    agent = ScriptedAgent(cfg_for(temp_roots), script)
    service = RunService(agent=agent, runtime_for=fake_runtime)
    conv_id = await new_conversation()
    run = await service.start_run(
        user_id="u1", conversation_id=conv_id,
        payload=SendRunReq(action="send", content=[{"type": "text", "text": "q"}], reasoning="off"),
    )
    await asyncio.sleep(0.05)
    await service.cancel_run("u1", run.id)
    async with readonly_session() as session:
        before = list((await session.exec(select(Message).where(Message.conversation_id == conv_id))).all())
    assert [row.role for row in before] == ["user", "assistant", "assistant"]
    assert before[-1].status == "cancelled"
    phase["value"] = 2
    resumed = await service.start_run(
        user_id="u1", conversation_id=conv_id,
        payload=ResumeRunReq(action="resume", reasoning="off"),
    )
    assert await wait_terminal(resumed.id) == "completed"
    async with readonly_session() as session:
        rows = list((await session.exec(
            select(Message).where(Message.conversation_id == conv_id).order_by(Message.id)
        )).all())
    assert not any(row.role == "tool" for row in rows)
    assert rows[-1].content == "继续完成"


@pytest.mark.asyncio
async def test_close_marks_interrupted_and_start_clears_orphans(
    test_engine: Any, temp_roots: Any,
) -> None:
    async def script(messages: list[Any], kwargs: Any):
        await asyncio.Event().wait()
        yield RunResult("completed")

    agent = ScriptedAgent(cfg_for(temp_roots), script)
    service = RunService(agent=agent, runtime_for=fake_runtime)
    conv_id = await new_conversation()
    run = await service.start_run(
        user_id="u1", conversation_id=conv_id,
        payload=SendRunReq(action="send", content=[{"type": "text", "text": "q"}], reasoning="off"),
    )
    await asyncio.sleep(0.05)
    await service.close()
    async with readonly_session() as session:
        row = await session.get(repo.AgentRun, run.id)
        assert row.status == "interrupted" and row.active_key is None
    async with session_scope() as session:
        orphan = repo.AgentRun(user_id="u1", conversation_id=conv_id, active_key=conv_id, status="running")
        session.add(orphan)
        await session.flush()
        orphan_id = orphan.id
    fresh = RunService(agent=agent, runtime_for=fake_runtime)
    await fresh.start()
    async with readonly_session() as session:
        row = await session.get(repo.AgentRun, orphan_id)
        assert row.status == "interrupted" and row.active_key is None




@pytest.mark.asyncio
async def test_subscribe_after_sequence_does_not_lose_frames(test_engine: Any) -> None:
    """运行结束后通道虽被移除，已持有引用的订阅者仍能按序号排空尾帧。"""
    from app.services.runs import RunStreamHub

    hub = RunStreamHub()
    hub.open_run("r-seq")
    hub.publish_event("r-seq", "message", {"n": 1})
    channel = hub.channel("r-seq")
    assert channel is not None
    hub.publish_event("r-seq", "message", {"n": 2})
    hub.publish_event("r-seq", "end", {"status": "completed"})
    hub.close_run("r-seq")

    events = [event async for event in channel.subscribe(1)]
    assert [(event.seq, event.name) for event in events] == [
        (2, "message"), (3, "end"),
    ]


@pytest.mark.asyncio
async def test_regenerate_removes_old_answer_before_running(test_engine: Any, temp_roots: Any) -> None:
    round_no = {"value": 0}

    async def script(messages: list[Any], kwargs: Any):
        round_no["value"] += 1
        if round_no["value"] > 1:
            assert all(not isinstance(message, AIMessage) for message in messages)
        yield PersistMessage(AIMessage(content=f"回答{round_no['value']}"))
        yield RunResult("completed")

    agent = ScriptedAgent(cfg_for(temp_roots), script)
    service = RunService(agent=agent, runtime_for=fake_runtime)
    conv_id = await new_conversation("regen")
    first = await service.start_run(
        user_id="regen", conversation_id=conv_id,
        payload=SendRunReq(action="send", content=[{"type": "text", "text": "问题"}], reasoning="off"),
    )
    assert await wait_terminal(first.id) == "completed"
    second = await service.start_run(
        user_id="regen", conversation_id=conv_id,
        payload=RegenerateRunReq(action="regenerate", reasoning="off"),
    )
    assert await wait_terminal(second.id) == "completed"
    async with readonly_session() as session:
        rows = list((await session.exec(
            select(Message).where(Message.conversation_id == conv_id).order_by(Message.id)
        )).all())
    assert [(row.role, row.content) for row in rows] == [
        ("user", "问题"), ("assistant", "回答2"),
    ]


def test_progress_event_forwards_finalized_tool_fields() -> None:
    """进度事件已经携带脱敏结果或来源，SSE 边界不再猜测或改写工具字段。"""
    from app.agent.execution.stream import _StreamAccumulator
    from app.storage.workspace import PublicPathFilter

    acc = _StreamAccumulator(initial_messages=[], paths=PublicPathFilter())
    search = acc.handle_custom((), {
        "type": "progress", "phase": "tool", "state": "completed", "name": "search_knowledge",
        "call_id": "c1", "result": "", "sources": [{"title": "笔记"}],
    })[0]
    assert search.data["sources"] == [{"title": "笔记"}]
    assert search.data["result"] == ""
    assert "artifact" not in search.data and "raw_result" not in search.data

    bash = acc.handle_custom((), {
        "type": "progress", "phase": "tool", "state": "failed", "name": "execute",
        "call_id": "c2", "result": "line1\nline2", "exit_code": 2,
    })[0]
    assert bash.data["result"] == "line1\nline2"
    assert bash.data["exit_code"] == 2
    assert "artifact" not in bash.data and "raw_result" not in bash.data
