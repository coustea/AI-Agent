"""验证真实 HTTP/SSE、快照提交、重新生成和取消的统一生命周期。"""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from collections.abc import AsyncIterator, Iterator
from contextvars import ContextVar
from pathlib import Path
from typing import Any

import pytest
import fitz
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from loguru import logger
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.chat import repo
from app.chat.context import PreparedTurn
from app.chat.schemas import RunResult, AgentEvent
from app.chat.service import ChatService, ConversationBusyError
from app.chat.workspace import WorkspaceBackend
from app.models import Conversation, Message
from app.response import HEARTBEAT_FRAME, sse_with_heartbeat
from tests.conftest import make_test_client, run_to_end


class ScriptAgent:
    """隔离模型外呼，保留真实 Service、文件和数据库执行链。"""

    enabled = True

    def __init__(self) -> None:
        """记录输入并提供可控失败、取消和并发等待。"""
        self.inputs = []
        self.fail = False
        self.started = asyncio.Event()
        self.release: asyncio.Event | None = None

    async def stream_run(
        self, prepared: PreparedTurn, result: RunResult, backend: WorkspaceBackend
    ) -> AsyncIterator[AgentEvent]:
        """生成真实工具轨迹和完整回答，失败前保留已执行文件副作用。"""
        self.inputs.append(prepared)
        result.context_messages = list(prepared.messages)
        self.started.set()
        await backend.awrite(
            str(prepared.principal.workspace_dir / "output/demo.md"), "# Demo\nHello Mentorly"
        )
        if self.release is not None:
            await self.release.wait()
        result.transcript.extend(
            [
                AIMessage(
                    content="先生成文件",
                    id="decision",
                    additional_kwargs={"agent": "tutor"},
                    tool_calls=[
                        {
                            "id": "c1",
                            "name": "write_file",
                            "args": {"file_path": "/output/demo.md", "content": "代码" * 500},
                        }
                    ],
                ),
                ToolMessage(
                    content="已保存",
                    name="write_file",
                    tool_call_id="c1",
                    additional_kwargs={"state": "completed"},
                ),
            ]
        )
        yield (
            "progress",
            {
                "type": "progress",
                "agent": "tutor",
                "phase": "tool",
                "name": "write_file",
                "call_id": "c1",
                "state": "completed",
                "elapsed_ms": 1,
                "result": "已保存",
            },
        )
        if self.fail:
            result.partial_text = "未完成的正文"
            raise RuntimeError("模拟运行失败")
        if prepared.enable_thinking:
            yield "thinking", {"text": "供应商思考", "call_id": "m1"}
        result.final_message = AIMessage(
            content="完整回答", id="native-final", response_metadata={"native": True}
        )
        result.context_messages.append(result.final_message)
        yield "message", {"text": "完整回答", "call_id": "m1"}


def parse_sse(raw: str) -> list[tuple[str, dict]]:
    """解析完整响应中的业务帧，忽略心跳。"""
    frames = []
    for block in raw.split("\n\n"):
        if block.startswith("event: ") and not block.startswith("event: end\n"):
            event, data = block.split("\n", 1)
            frames.append((event[7:], json.loads(data[6:])))
    return frames


async def login(client: Any) -> dict[str, str]:
    """使用真实注册流程获取测试身份。"""
    response = await client.post(
        "/api/v1/auth/register",
        json={"username": "Tester", "email": "test@example.com", "password": "password123"},
    )
    return {"Authorization": "Bearer " + response.json()["data"]["token"]}


@pytest.mark.parametrize("limit", [-1, 0, 1, 2, 50, 200, 201])
async def test_conversation_list_validates_limit_at_route(
    test_engine: Any, temp_roots: tuple[Path, Path], limit: int
) -> None:
    """路由统一校验数量边界，查询继续过滤归属与软删除并按活跃时间排序。"""
    async with make_test_client(
        agent=ScriptAgent(), workspace_root=temp_roots[0], memory_root=temp_roots[1]
    ) as client:
        headers = await login(client)
        ids = []
        for title in ("第一条", "第二条", "第三条", "已删除"):
            response = await client.post(
                "/api/v1/conversations", headers=headers, json={"title": title}
            )
            ids.append(response.json()["data"]["id"])
        await client.delete(f"/api/v1/conversations/{ids.pop()}", headers=headers)
        async with AsyncSession(test_engine) as session:
            await repo.create_conversation(session, "another-user", "其他用户")
            await session.commit()
        response = await client.get(f"/api/v1/conversations?limit={limit}", headers=headers)
        if not 1 <= limit <= 200:
            assert response.status_code == 400
            return
        assert response.status_code == 200
        assert [item["id"] for item in response.json()["data"]] == list(reversed(ids))[:limit]


@pytest.mark.parametrize("status", ["completed", "failed", "cancelled"])
async def test_tool_history_matches_agent_and_parent_call(
    db_session: AsyncSession, temp_roots: tuple[Path, Path], status: str
) -> None:
    """交错返回按代理和父调用正确归组，未返回调用保留终态且孤立结果不伪造关联。"""
    conv = await repo.create_conversation(db_session, "u")
    identities = [
        ("tutor", None),
        ("worker", "p1"),
        ("worker", "p2"),
        ("explorer", "p1"),
        ("worker", "unfinished"),
    ]
    decisions = [
        AIMessage(
            content="",
            additional_kwargs={"agent": agent, "parent_call_id": parent},
            tool_calls=[
                {"id": "shared", "name": "read_file", "args": {"file_path": f"/{index}.md"}}
            ],
        )
        for index, (agent, parent) in enumerate(identities)
    ]
    results = [
        ToolMessage(
            content=f"{agent}/{parent}",
            tool_call_id="shared",
            additional_kwargs={
                "agent": agent,
                "parent_call_id": parent,
                "state": "failed" if parent == "p2" else "completed",
            },
        )
        for agent, parent in reversed(identities[:-1])
    ]
    results.append(ToolMessage(content="孤立结果", tool_call_id="unknown"))
    await repo.save_run(
        db_session,
        conv,
        [
            repo.to_message_row(message, "completed", visible=False)
            for message in [*decisions, *results]
        ],
        Message(role="assistant", visible=True, content="结束", status=status),
        context_messages=[],
    )
    service = ChatService(agent=None, workspace_root=temp_roots[0], memory_root=temp_roots[1])
    rows = await service.list_messages(db_session, conv.id, "u")
    steps = [step for block in rows[0].blocks if block.type == "tools" for step in block.steps]
    assert len(steps) == len(identities)
    for step, (agent, parent) in zip(steps, identities, strict=True):
        assert (step.agent, step.parent_call_id) == (agent, parent)
        if parent == "unfinished":
            assert step.result == ""
            assert step.status == ("cancelled" if status == "cancelled" else "failed")
        else:
            assert step.result == f"{agent}/{parent}"
            assert step.status == ("failed" if parent == "p2" else "completed")


@pytest.mark.parametrize("thinking", [False, True])
async def test_chat_full_sse_flow_and_workspace_download(
    test_engine: Any, temp_roots: tuple[Path, Path], thinking: bool
) -> None:
    """验证流式对话、完整消息落库、结构化工具历史、跨轮快照和下载。"""
    ws, memory = temp_roots
    agent = ScriptAgent()
    async with make_test_client(agent=agent, workspace_root=ws, memory_root=memory) as client:
        headers = await login(client)
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        url = f"/api/v1/conversations/{conv}"
        response = await run_to_end(client, 
            url + "/runs",
            headers=headers,
            json={"content": "写文件", "enable_thinking": thinking},
        )
        assert response.status_code == 200
        events = parse_sse(response.text)
        assert events[-1][0] == "done" and events[-1][1]["status"] == "completed"
        assert any(event == "thinking" for event, _ in events) == thinking
        assert {event for event, _ in events}.isdisjoint({"tool_start", "tool_end"})
        rows = (await client.get(url + "/messages", headers=headers)).json()["data"]
        assert [row["role"] for row in rows] == ["user", "assistant"]
        steps = [
            step
            for block in rows[-1]["blocks"]
            if block["type"] == "tools"
            for step in block["steps"]
        ]
        assert steps[0]["status"] == "completed" and isinstance(steps[0]["args"], dict)
        assert steps[0]["args"]["content"].endswith("…")
        files = (await client.get(url + "/outputs", headers=headers)).json()["data"]
        assert [item["name"] for item in files] == ["demo.md"]
        assert not any(event == "artifact_created" for event, _ in events)
        assert not any(block["type"] == "artifact" for block in rows[-1]["blocks"] or [])
        assert (
            await client.get(files[0]["download_url"], headers=headers)
        ).text == "# Demo\nHello Mentorly"
        await run_to_end(client, url + "/runs", headers=headers, json={"content": "追问"})
        assert agent.inputs[-1].messages[-2].id == "native-final"
        async with AsyncSession(test_engine) as session:
            stored = await session.get(Conversation, conv)
            assert stored.context_messages[-1]["data"]["response_metadata"] == {"native": True}
        assert (
            await client.patch(url, headers=headers, json={"title": "新标题"})
        ).status_code == 200
        assert (await client.delete(url, headers=headers)).status_code == 200


async def test_video_and_document_live_outputs_and_download(test_engine: Any, temp_roots: tuple[Path, Path]) -> None:
    """真实生成短视频与 PDF，验证未结束即可从 output 列举、鉴权 Range 下载及完成后仍可访问。"""
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        pytest.skip("真实媒体验证需要 ffmpeg")

    class MediaAgent:
        """使用本地真实渲染代替模型外呼，保留完整 HTTP 与数据库链路。"""

        enabled = True

        def __init__(self) -> None:
            """允许在发布后、最终回答前观察即时产物。"""
            self.published = asyncio.Event()
            self.release = asyncio.Event()

        async def stream_run(self, prepared: PreparedTurn, result: RunResult, backend: WorkspaceBackend) -> AsyncIterator[AgentEvent]:
            """生成实际可解析文件，经过同一个显式发布工具后再完成回答。"""
            output = prepared.principal.workspace_dir / "output"
            video = output / "演示.mp4"
            await asyncio.to_thread(subprocess.run, [ffmpeg, "-v", "error", "-f", "lavfi", "-i", "color=c=black:s=32x32:d=0.2", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(video)], check=True, capture_output=True, timeout=10)
            document = output / "讲义.pdf"
            with fitz.open() as pdf:
                page = pdf.new_page()
                page.insert_text((72, 72), "A real document")
                pdf.save(document)
            self.published.set()
            await self.release.wait()
            result.context_messages = list(prepared.messages)
            result.final_message = AIMessage(content="视频与讲义已完成", id="media-final")
            yield "message", {"text": "视频与讲义已完成", "call_id": "final"}

    agent = MediaAgent()
    async with make_test_client(agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1]) as client:
        headers = await login(client)
        conversation = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        base = f"/api/v1/conversations/{conversation}"
        started = await client.post(base + "/runs", headers=headers, json={"content": "制作视频和讲义"})
        run = started.json()["data"]
        await asyncio.wait_for(agent.published.wait(), timeout=15)
        try:
            live = (await client.get(base + "/outputs", headers=headers)).json()["data"]
            assert {item["name"] for item in live} == {"演示.mp4", "讲义.pdf"}
            other = await client.post("/api/v1/auth/register", json={"username": "Other", "email": "other@example.com", "password": "password123"})
            other_headers = {"Authorization": "Bearer " + other.json()["data"]["token"]}
            assert (await client.get(base + "/outputs", headers=other_headers)).status_code == 404
            for output in live:
                response = await client.get(output["download_url"], headers=headers)
                assert response.status_code == 200 and len(response.content) == output["size"]
                assert response.headers["content-type"] in {"video/mp4", "application/pdf"}
                ranged = await client.get(output["download_url"], headers={**headers, "Range": "bytes=0-31"})
                assert ranged.status_code == 206 and ranged.content == response.content[:32]
                assert (await client.get(output["download_url"], headers=other_headers)).status_code == 404
        finally:
            agent.release.set()
        response = await client.get(f"/api/v1/runs/{run['id']}/events", headers=headers)
        assert parse_sse(response.text)[-1][0] == "done"
        history = (await client.get(base + "/messages", headers=headers)).json()["data"]
        restored = (await client.get(base + "/outputs", headers=headers)).json()["data"]
        assert {item["name"] for item in restored} == {"演示.mp4", "讲义.pdf"}
        assert not any(block["type"] == "artifact" for block in history[-1]["blocks"] or [])


@pytest.mark.parametrize("failed", [False, True])
async def test_regenerate_is_atomic_and_restores_input_snapshot(
    test_engine: Any, temp_roots: tuple[Path, Path], failed: bool
) -> None:
    """重新生成成功才替换；失败不丢旧回答、旧快照或已有文件。"""
    agent = ScriptAgent()
    async with make_test_client(
        agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1]
    ) as client:
        headers = await login(client)
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        url = f"/api/v1/conversations/{conv}"
        await run_to_end(client, url + "/runs", headers=headers, json={"content": "原问题"})
        before = (await client.get(url + "/messages", headers=headers)).json()["data"]
        original_outputs = (await client.get(url + "/outputs", headers=headers)).json()["data"]
        assert [item["name"] for item in original_outputs] == ["demo.md"]
        agent.fail = failed
        events = parse_sse((await run_to_end(client, url + "/runs", headers=headers)).text)
        after = (await client.get(url + "/messages", headers=headers)).json()["data"]
        assert len(after) == 2 and len(agent.inputs[-1].messages) == 1
        if failed:
            assert after == before and events[-1][0] == "error"
            assert not any(name == "done" for name, _ in events)
            assert (await client.get(url + "/outputs", headers=headers)).json()["data"] == original_outputs
        else:
            assert events[-1][0] == "done" and events[-1][1]["message_id"] == after[-1]["id"]
            outputs = (await client.get(url + "/outputs", headers=headers)).json()["data"]
            assert [item["name"] for item in outputs] == ["demo.md"]
            assert (await client.get(outputs[0]["download_url"], headers=headers)).text == "# Demo\nHello Mentorly"
        assert list(temp_roots[0].rglob("demo.md"))


async def test_save_failure_reports_error_without_done(
    test_engine: Any, temp_roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """提交失败回滚，不能发送表示结果已保存的终态。"""

    async def fail(*args: Any, **kwargs: Any) -> None:
        """模拟保存阶段系统错误。"""
        raise RuntimeError("database failed")

    monkeypatch.setattr(ChatService, "save_result", fail)
    async with make_test_client(
        agent=ScriptAgent(), workspace_root=temp_roots[0], memory_root=temp_roots[1]
    ) as client:
        headers = await login(client)
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        events = parse_sse(
            (
                await run_to_end(client, 
                    f"/api/v1/conversations/{conv}/runs",
                    headers=headers,
                    json={"content": "问题"},
                )
            ).text
        )
        assert events[-1][0] == "error" and all(name != "done" for name, _ in events)


async def test_disconnected_observer_does_not_cancel_and_explicit_stop_saves(
    db_session: AsyncSession, test_engine: Any, temp_roots: tuple[Path, Path]
) -> None:
    """观察者退出后运行继续；显式停止才清理并保存取消结果。"""
    agent = ScriptAgent()
    agent.release = asyncio.Event()
    service = ChatService(agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1])
    conv = await repo.create_conversation(db_session, "u", "测试")
    await db_session.commit()
    run = await service.start_run(db_session, user_id="u", conversation_id=conv.id,
                                  question="问题", attachment_ids=[], enable_thinking=False)
    await agent.started.wait()
    observer = service.events(await service.get_run("u", run.id), 0)
    await anext(observer)
    await observer.aclose()
    assert (await service.get_run("u", run.id)).status == "running"
    with pytest.raises(ConversationBusyError):
        await service.start_run(db_session, user_id="u", conversation_id=conv.id,
                                question="冲突", attachment_ids=[], enable_thinking=False)
    other = ChatService(agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1])
    async with AsyncSession(test_engine, expire_on_commit=False) as other_session:
        with pytest.raises(ConversationBusyError):
            await other.start_run(other_session, user_id="u", conversation_id=conv.id,
                                 question="数据库互斥", attachment_ids=[], enable_thinking=False)
        with pytest.raises(ConversationBusyError):
            await other.delete_conversation(other_session, conv.id, "u")
    stopped = await service.cancel_run("u", run.id)
    assert stopped.status == "cancelled" and not service._tasks
    async with AsyncSession(test_engine) as session:
        rows = list((await session.exec(select(Message).where(Message.conversation_id == conv.id))).all())
        assert rows[-1].status == "cancelled"
        assert (await session.get(Conversation, conv.id)).context_messages[-1]["type"] == "human"


async def test_sse_with_heartbeat_preserves_contextvars_and_emits_heartbeat() -> None:
    """心跳不改变业务事件或生产协程的上下文，关闭时回收生产任务。"""
    ctx = ContextVar("test", default=None)

    async def source() -> AsyncIterator[AgentEvent]:
        """提供跨等待和 yield 的运行作用域。"""
        token = ctx.set("run")
        try:
            yield "message", {"text": "第一段"}
            await asyncio.sleep(0.03)
            assert ctx.get() == "run"
            yield "done", {"status": "completed"}
        finally:
            ctx.reset(token)

    frames = [frame async for frame in sse_with_heartbeat(source(), heartbeat_seconds=0.01)]
    assert HEARTBEAT_FRAME in frames and ctx.get() is None


@pytest.mark.parametrize("timeout", [False, True])
async def test_profile_sync_failure_does_not_reclassify_committed_answer(
    test_engine: Any,
    temp_roots: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    log_messages: list[str],
    timeout: bool,
) -> None:
    """对话提交后画像失败只记录独立错误，不把已保存消息标为失败。"""
    from app.profile import service as profile

    class Updating(ScriptAgent):
        """模拟 Agent 在对话中更新画像文件。"""

        async def stream_run(
            self, prepared: PreparedTurn, result: RunResult, backend: WorkspaceBackend
        ) -> AsyncIterator[AgentEvent]:
            """更新文件后执行原有脚本响应。"""
            (prepared.principal.memory_dir / "AGENTS.md").write_text("修改后的记忆")
            async for event in super().stream_run(prepared, result, backend):
                yield event

    async def fail(*args: Any, **kwargs: Any) -> Any:
        """模拟独立画像数据库故障。"""
        if timeout:
            await asyncio.sleep(10)
        raise RuntimeError("profile unavailable")

    original_timeout = asyncio.timeout

    def short_timeout(delay: float | None) -> asyncio.Timeout:
        """缩短画像等待上限，清理仍即时完成。"""
        return original_timeout(0.02 if timeout and delay == 5 else delay)

    monkeypatch.setattr(asyncio, "timeout", short_timeout)
    monkeypatch.setattr(profile, "sync_memory_from_disk", fail)
    async with make_test_client(
        agent=Updating(), workspace_root=temp_roots[0], memory_root=temp_roots[1]
    ) as client:
        headers = await login(client)
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        events = parse_sse(
            (
                await run_to_end(client, 
                    f"/api/v1/conversations/{conv}/runs",
                    headers=headers,
                    json={"content": "问题"},
                )
            ).text
        )
        assert events[-1][0] == "done" and events[-1][1]["status"] == "completed"

    text = "\n".join(log_messages)
    assert "画像同步未完成，已提交的对话结果保留" in text
    assert ("画像同步达到 5 秒上限" if timeout else "profile unavailable") in text


async def test_run_timeout_includes_attachment_preparation(
    test_engine: Any, temp_roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """准备阶段已经处于 SSE 内，并且纳入整轮超时。"""
    from dataclasses import replace

    from app.chat import service as module

    agent = ScriptAgent()

    async def slow(*args: Any, **kwargs: Any) -> Any:
        """模拟附件外呼阻塞。"""
        await asyncio.sleep(10)

    monkeypatch.setattr(module, "prepare_turn", slow)
    monkeypatch.setattr(
        module,
        "settings",
        replace(module.settings, agent=replace(
            module.settings.agent,
            execution=replace(module.settings.agent.execution, run_timeout=0.2),
        )),
    )
    async with make_test_client(
        agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1]
    ) as client:
        headers = await login(client)
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        events = parse_sse(
            (
                await run_to_end(client, 
                    f"/api/v1/conversations/{conv}/runs",
                    headers=headers,
                    json={"content": "问题"},
                )
            ).text
        )
        assert events[0][0] == "progress" and events[0][1]["phase"] == "prepare"
        assert events[-1][0] == "done" and events[-1][1]["status"] == "failed"
        assert not agent.inputs
        async with AsyncSession(test_engine) as session:
            assert (await session.get(Conversation, conv)).context_messages == []


async def test_failed_regeneration_save_rolls_back_original_answer(
    test_engine: Any, temp_roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """删除旧回答后的数据库写入失败，也必须在同一事务恢复原消息。"""
    agent = ScriptAgent()
    async with make_test_client(
        agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1]
    ) as client:
        headers = await login(client)
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        url = f"/api/v1/conversations/{conv}"
        await run_to_end(client, url + "/runs", headers=headers, json={"content": "原问题"})
        before = (await client.get(url + "/messages", headers=headers)).json()["data"]

        async def fail(*args: Any, **kwargs: Any) -> Any:
            """在删除后模拟写入失败。"""
            raise RuntimeError("transaction failed")

        monkeypatch.setattr(repo, "save_run", fail)
        events = parse_sse((await run_to_end(client, url + "/runs", headers=headers)).text)
        assert events[-1][0] == "error" and all(name != "done" for name, _ in events)
        assert (await client.get(url + "/messages", headers=headers)).json()["data"] == before


async def test_closing_heartbeat_stream_releases_backpressured_producer() -> None:
    """慢消费不会无限堆积事件，关闭时生产协程仍能退出。"""
    emitted = 0
    closed = False

    async def source() -> AsyncIterator[AgentEvent]:
        """模拟持续输出但前端停止消费。"""
        nonlocal emitted, closed
        try:
            for i in range(10000):
                emitted += 1
                yield "message", {"text": str(i)}
        finally:
            closed = True

    stream = sse_with_heartbeat(source())
    await anext(stream)
    await stream.aclose()
    assert emitted < 40 and closed


async def test_asgi_cancel_scope_waits_for_source_finalizer() -> None:
    """ASGI 持续取消也必须等待源流的清理作用域完成。"""
    import anyio

    started = asyncio.Event()
    closed = False

    async def source() -> AsyncIterator[AgentEvent]:
        """取消后仍有异步保存或资源回收。"""
        nonlocal closed
        try:
            yield "message", {"text": "片段"}
            started.set()
            await asyncio.sleep(10)
        finally:
            await asyncio.sleep(0.02)
            closed = True

    async def consume() -> None:
        """在真实 AnyIO 取消作用域中消费响应。"""
        async for _ in sse_with_heartbeat(source()):
            pass

    async with anyio.create_task_group() as group:
        group.start_soon(consume)
        await started.wait()
        group.cancel_scope.cancel()
    assert closed


async def test_preparation_failure_keeps_existing_context_metrics(
    db_session: AsyncSession, test_engine: Any, temp_roots: tuple[Path, Path]
) -> None:
    """没有新的实际请求时，不用默认统计覆盖已有有效上下文。"""
    from app.chat.messages import dump_messages

    conv = await repo.create_conversation(db_session, "u", "统计保留")
    conv.context_messages = dump_messages([HumanMessage(content="上轮输入")])
    conv.context_tokens = 314
    conv.context_breakdown = {"user": 314}
    db_session.add(conv)
    await db_session.commit()
    service = ChatService(
        agent=ScriptAgent(), workspace_root=temp_roots[0], memory_root=temp_roots[1]
    )
    result = RunResult(status="failed", error="准备失败")
    await service.save_result(conv, result, user_message_id=1, regenerate=False)
    async with AsyncSession(test_engine) as session:
        restored = await session.get(Conversation, conv.id)
        assert restored.context_tokens == 314 and result.context_tokens == 314
        assert restored.context_breakdown == {"user": 314}


@pytest.fixture()
def log_messages() -> Iterator[list[str]]:
    """收集日志正文，避免在测试中连接真实服务。"""
    messages: list[str] = []
    sink = logger.add(messages.append, format="{message}")
    try:
        yield messages
    finally:
        logger.remove(sink)


@pytest.mark.parametrize("outer_timeout", [False, True])
async def test_turn_timeout_reason_distinguishes_scope(
    test_engine: Any,
    temp_roots: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    log_messages: list[str],
    outer_timeout: bool,
) -> None:
    """只有整轮期限到期才能归因整轮超时，内部超时保留原原因和阶段。"""
    from dataclasses import replace

    from app.chat import service as module

    async def prepare(*args: Any, **kwargs: Any) -> Any:
        """分别模拟整轮到期与附件请求自身超时。"""
        if outer_timeout:
            await asyncio.sleep(10)
        raise TimeoutError("附件连接读取超时")

    monkeypatch.setattr(module, "prepare_turn", prepare)
    monkeypatch.setattr(
        module,
        "settings",
        replace(
            module.settings,
            agent=replace(
                module.settings.agent,
                execution=replace(module.settings.agent.execution, run_timeout=0.1 if outer_timeout else 10),
            ),
        ),
    )
    async with make_test_client(
        agent=ScriptAgent(), workspace_root=temp_roots[0], memory_root=temp_roots[1]
    ) as client:
        headers = await login(client)
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        events = parse_sse(
            (
                await run_to_end(client, 
                    f"/api/v1/conversations/{conv}/runs",
                    headers=headers,
                    json={"content": "问题"},
                )
            ).text
        )
    text = "\n".join(log_messages)
    assert "发生阶段：附件准备" in text
    if outer_timeout:
        assert "整轮执行达到 0.1 秒上限" in text
    else:
        assert "附件连接读取超时" in text and "整轮执行达到" not in text
    assert events[-1][0] == "done" and events[-1][1]["status"] == "failed"


@pytest.mark.parametrize(("stage", "timeout"), [("资源清理", False), ("结果保存", False), ("结果保存", True)])
async def test_finalization_errors_report_exact_operation(
    test_engine: Any,
    temp_roots: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    log_messages: list[str],
    stage: str,
    timeout: bool,
) -> None:
    """清理与保存异常分别显示来源和真实原因，始终不发送保存成功终态。"""
    from app.chat import service as module

    original_timeout = asyncio.timeout

    def short_timeout(delay: float | None) -> asyncio.Timeout:
        """仅缩短待测收尾阶段时限，保持整轮与其他操作的原限额。"""
        expected = 5 if stage == "资源清理" else 10
        return original_timeout(0.02 if timeout and delay == expected else delay)

    async def fail(*args: Any, **kwargs: Any) -> None:
        """触发待测步骤的超时或具体数据库、磁盘异常。"""
        if timeout:
            await asyncio.sleep(0.1)
        else:
            raise (
                PermissionError("目标文件权限不足")
                if stage == "资源清理"
                else ConnectionRefusedError("数据库拒绝连接")
            )

    monkeypatch.setattr(module.asyncio, "timeout", short_timeout)
    if stage == "资源清理":
        monkeypatch.setattr(WorkspaceBackend, "close", fail)
    else:
        monkeypatch.setattr(ChatService, "save_result", fail)
    async with make_test_client(
        agent=ScriptAgent(), workspace_root=temp_roots[0], memory_root=temp_roots[1]
    ) as client:
        headers = await login(client)
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        events = parse_sse(
            (
                await run_to_end(client, 
                    f"/api/v1/conversations/{conv}/runs",
                    headers=headers,
                    json={"content": "问题"},
                )
            ).text
        )
        # 清理超时时等待仍受监管的后台任务结束，避免测试退出时遗留任务。
        await asyncio.sleep(0.11 if timeout and stage == "资源清理" else 0)
    text = "\n".join(log_messages)
    assert stage + "未完成" in text
    if timeout:
        assert stage + "达到" in text and "等待上限" in text
    else:
        assert ("目标文件权限不足" if stage == "资源清理" else "数据库拒绝连接") in text
    if stage == "资源清理":
        # 资源清理异常记录警告日志，但保留已保存回答的正常完成终态。
        assert events[-1][0] == "done" and events[-1][1]["status"] == "completed"
    else:
        assert events[-1][0] == "error" and not any(kind == "done" for kind, _ in events)
