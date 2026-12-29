"""新运行主干：Agent 输出落盘、取消续跑、单进程事件重放与启动清理。"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import Any

import pytest
from langchain_core.messages import AIMessage, ToolMessage

from app.agent.execution.contracts import LiveEvent, PersistMessage, RunResult
from app.agent.execution.history import build_history
from app.chat_records import text_blocks
from app.config.config import settings
from app.core.database import readonly_session, session_scope
from app.models import AgentRun, Message, User
from app.repositories import conversation as conversation_repo
from app.repositories import runs as run_repo
from app.services.runs import RunService
from app.schemas.chat import SendRunReq, RegenerateRunReq, ResumeRunReq
from sqlmodel import select


class ScriptedRun:
    """测试脚本驱动的本轮 Agent，模拟流式事件与取消草稿语义。"""

    def __init__(self, agent: "ScriptedAgent", messages: list[Any], kwargs: dict[str, Any]) -> None:
        self._agent = agent
        self._messages = messages
        self._kwargs = kwargs
        self.context_snapshot = {
            "model": "test/model",
            "phase": "estimate",
            "estimated": True,
            "input_tokens": 10,
            "output_tokens": 0,
            "input_budget": 1000,
            "context_window": 1200,
            "overflow": False,
            "breakdown": [],
        }

    async def stream(self):
        """按脚本产出输出，并在取消时把未落盘正文作为 draft_text 带回。"""
        draft: list[str] = []
        try:
            async for item in self._agent._script(self._messages, self._kwargs):
                if isinstance(item, PersistMessage) and item.role == "assistant":
                    draft.clear()
                elif isinstance(item, LiveEvent) and item.name == "message":
                    draft.append(str(item.data.get("text") or ""))
                yield item
        except asyncio.CancelledError:
            yield RunResult("cancelled", "任务已停止", "cancelled", draft_text="".join(draft))


class ScriptedAgent:
    """按测试脚本产出 AgentOutput，并记录收到的模型上下文。"""

    def __init__(self, cfg: Any, script: Any) -> None:
        self.cfg = cfg
        self.enabled = True
        self._script = script
        self.seen_messages: list[list[Any]] = []

    @asynccontextmanager
    async def create_run(self, history: Any, *, principal: Any, text_budget: int, **kwargs: Any):
        """按真实历史构建路径还原消息，再交给脚本产出输出。"""
        messages = await build_history(
            history, workspace_dir=principal.workspace_dir,
            text_budget=text_budget, vision=False,
        )
        self.seen_messages.append(messages)
        self.seen_kwargs = kwargs
        yield ScriptedRun(self, messages, kwargs)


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
            run = await session.get(AgentRun, run_id)
            if run is not None and run.status not in run_repo.ACTIVE_RUN_STATUSES:
                return run.status
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("run did not finish")
        await asyncio.sleep(0.02)




async def new_conversation(user_id: str = "u1") -> str:
    """创建测试账号与会话；新账号不会初始化学习画像。"""
    async with session_scope() as session:
        session.add(User(id=user_id, email=f"{user_id}@example.com", username=user_id, password_hash="x"))
        conv = await conversation_repo.create_conversation(session, user_id)
        await session.flush()
        return conv.id

@pytest.mark.asyncio
async def test_thinking_live_but_not_persisted(test_engine: Any, temp_roots: Any) -> None:
    async def script(messages: list[Any], kwargs: Any):
        yield LiveEvent("thinking", {"text": "internal reasoning", "call_id": "m1"})
        yield LiveEvent("message", {"text": "answer", "call_id": "m1"})
        yield PersistMessage(role="assistant", content_blocks=text_blocks("answer"), thinking="secret")
        yield RunResult("completed")

    agent = ScriptedAgent(cfg_for(temp_roots), script)
    service = RunService(agent=agent)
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
    assert [(row.role, row.content_blocks[0]["text"]) for row in rows] == [
        ("user", "hello"), ("assistant", "answer"),
    ]
    assert "secret" not in str(rows[1].content_blocks)
    assert rows[1].thinking == "secret"


def test_content_blocks_preserve_ordered_input() -> None:
    from app.chat_records import MessageRow

    row = MessageRow(
        id=1, turn_id=1, role="user",
        content_blocks=(
            {"type": "text", "text": "hello"},
            {"type": "file", "attachment_id": "a"},
        ),
    )
    assert row.content_blocks == (
        {"type": "text", "text": "hello"},
        {"type": "file", "attachment_id": "a"},
    )


@pytest.mark.asyncio
async def test_memory_hub_replays_after_sequence_and_closes(test_engine: Any) -> None:
    """进程内通道按整数序号重放事件，收到结束帧后退出。"""
    from app.services.run_events import RunEventBus

    hub = RunEventBus()
    hub.open_run("r1")
    hub.publish("r1", "message", {"n": 1})
    hub.publish("r1", "message", {"n": 2})

    async def collect() -> list[Any]:
        channel = hub.channel("r1")
        assert channel is not None
        return [event async for event in channel.subscribe(1)]

    task = asyncio.create_task(collect())
    await asyncio.sleep(0)
    hub.publish("r1", "end", {"status": "completed"})
    hub.close_run("r1")
    events = await asyncio.wait_for(task, timeout=1)
    assert [(event.seq, event.name) for event in events] == [
        (2, "message"), (3, "end"),
    ]


@pytest.mark.asyncio
async def test_memory_hub_user_status_stream_snapshot_and_close() -> None:
    """用户状态流先发数据库快照，再接收实时状态，服务关闭时退出。"""
    from app.services.run_events import RunEventBus

    async def load_snapshot() -> dict[str, Any]:
        return {"type": "snapshot", "runs": []}

    hub = RunEventBus()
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
        yield PersistMessage(
            role="assistant", content_blocks=(),
            tool_calls=({"id": "c1", "name": "read_file", "args": {}, "type": "tool_call"},),
        )
        yield PersistMessage(
            role="tool", content_blocks=text_blocks("result"),
            tool_call_id="c1", tool_name="read_file",
        )
        yield LiveEvent("message", {"text": "partial ", "call_id": "m2"})
        await gate.wait()
        yield RunResult("cancelled")

    agent = ScriptedAgent(cfg_for(temp_roots), script)
    service = RunService(agent=agent)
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
    assert rows[3].content_blocks[0]["text"].startswith("partial")
    assert "cancelled" in rows[3].status


@pytest.mark.asyncio
async def test_resume_uses_persisted_tool_compensation(test_engine: Any, temp_roots: Any) -> None:
    phase = {"value": 1}

    async def script(messages: list[Any], kwargs: Any):
        if phase["value"] == 1:
            yield PersistMessage(role="assistant", content_blocks=(), tool_calls=(
                {"id": "c1", "name": "read_file", "args": {}, "type": "tool_call"},
            ))
            await asyncio.Event().wait()
        # 取消收尾已在数据库中补齐未完成工具回执，续跑直接读取自洽历史。
        tool_messages = [message for message in messages if isinstance(message, ToolMessage)]
        assert tool_messages and tool_messages[-1].tool_call_id == "c1"
        assert "工具调用未完成" in str(tool_messages[-1].text)
        yield PersistMessage(role="assistant", content_blocks=text_blocks("继续完成"))
        yield RunResult("completed")

    agent = ScriptedAgent(cfg_for(temp_roots), script)
    service = RunService(agent=agent)
    conv_id = await new_conversation()
    run = await service.start_run(
        user_id="u1", conversation_id=conv_id,
        payload=SendRunReq(action="send", content=[{"type": "text", "text": "q"}], reasoning="off"),
    )
    await asyncio.sleep(0.05)
    await service.cancel_run("u1", run.id)
    async with readonly_session() as session:
        before = list((await session.exec(select(Message).where(Message.conversation_id == conv_id))).all())
    assert [row.role for row in before] == ["user", "assistant", "tool", "assistant"]
    assert before[-1].status == "cancelled"
    phase["value"] = 2
    resumed = await service.start_run(
        user_id="u1", conversation_id=conv_id,
        payload=ResumeRunReq(action="resume", reasoning="off", turn_id=run.turn_id),
    )
    assert await wait_terminal(resumed.id) == "completed"
    async with readonly_session() as session:
        rows = list((await session.exec(
            select(Message).where(Message.conversation_id == conv_id).order_by(Message.id)
        )).all())
    assert any(row.role == "tool" and row.status == "interrupted" for row in rows)
    assert rows[-1].content_blocks == [{"type": "text", "text": "继续完成"}]


@pytest.mark.asyncio
async def test_close_marks_interrupted_and_start_clears_orphans(
    test_engine: Any, temp_roots: Any,
) -> None:
    async def script(messages: list[Any], kwargs: Any):
        await asyncio.Event().wait()
        yield RunResult("completed")

    agent = ScriptedAgent(cfg_for(temp_roots), script)
    service = RunService(agent=agent)
    conv_id = await new_conversation()
    run = await service.start_run(
        user_id="u1", conversation_id=conv_id,
        payload=SendRunReq(action="send", content=[{"type": "text", "text": "q"}], reasoning="off"),
    )
    await asyncio.sleep(0.05)
    await service.close()
    async with readonly_session() as session:
        row = await session.get(AgentRun, run.id)
        assert row.status == "interrupted" and row.finished_at is not None
    async with session_scope() as session:
        orphan = AgentRun(user_id="u1", conversation_id=conv_id, turn_id=run.turn_id, status="running")
        session.add(orphan)
        await session.flush()
        orphan_id = orphan.id
    fresh = RunService(agent=agent)
    await fresh.start()
    async with readonly_session() as session:
        row = await session.get(AgentRun, orphan_id)
        assert row.status == "interrupted" and row.finished_at is not None




@pytest.mark.asyncio
async def test_subscribe_after_sequence_does_not_lose_frames(test_engine: Any) -> None:
    """运行结束后通道虽被移除，已持有引用的订阅者仍能按序号排空尾帧。"""
    from app.services.run_events import RunEventBus

    hub = RunEventBus()
    hub.open_run("r-seq")
    hub.publish("r-seq", "message", {"n": 1})
    channel = hub.channel("r-seq")
    assert channel is not None
    hub.publish("r-seq", "message", {"n": 2})
    hub.publish("r-seq", "end", {"status": "completed"})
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
        yield PersistMessage(role="assistant", content_blocks=text_blocks(f"回答{round_no['value']}"))
        yield RunResult("completed")

    agent = ScriptedAgent(cfg_for(temp_roots), script)
    service = RunService(agent=agent)
    conv_id = await new_conversation("regen")
    first = await service.start_run(
        user_id="regen", conversation_id=conv_id,
        payload=SendRunReq(action="send", content=[{"type": "text", "text": "问题"}], reasoning="off"),
    )
    assert await wait_terminal(first.id) == "completed"
    second = await service.start_run(
        user_id="regen", conversation_id=conv_id,
        payload=RegenerateRunReq(action="regenerate", reasoning="off", turn_id=first.turn_id),
    )
    assert await wait_terminal(second.id) == "completed"
    async with readonly_session() as session:
        rows = list((await session.exec(
            select(Message).where(Message.conversation_id == conv_id).order_by(Message.id)
        )).all())
    assert [(row.role, row.content_blocks[0]["text"]) for row in rows] == [
        ("user", "问题"), ("assistant", "回答2"),
    ]


def test_progress_event_forwards_finalized_tool_fields() -> None:
    """进度事件已经携带脱敏结果或来源，SSE 边界不再猜测或改写工具字段。"""
    from app.agent.execution.stream import _StreamAccumulator

    acc = _StreamAccumulator(initial_messages=[])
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
