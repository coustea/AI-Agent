"""验证真实 HTTP/SSE、快照提交、重新生成和取消的统一生命周期。"""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from dataclasses import replace
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest
import fitz
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from loguru import logger
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.repositories import chat as repo
from app.agent.runtime.contracts import (
    STATUS_COMPLETED,
    AgentOutput,
    ChatPrincipal,
    RunOutcome,
    StreamEvent,
)
from app.schemas.chat import SendRunReq
from app.services import chat as chat_service
from app.services.runs import ConversationBusyError, RunService
from app.agent.runtime.backend import build_backend
from app.core.config import settings
from app.models import AgentRun, Conversation, Message
from tests.conftest import make_test_client, run_to_end


class ScriptAgent:
    """隔离模型外呼，保留真实 Service、文件和数据库执行链。"""

    enabled = True
    cfg = settings

    def __init__(self) -> None:
        """记录输入并提供可控失败、取消和并发等待。"""
        self.inputs: list[list[BaseMessage]] = []
        self.principals: list[ChatPrincipal] = []
        self.fail = False
        self.started = asyncio.Event()
        self.release: asyncio.Event | None = None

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
        """生成真实工具轨迹和完整回答，失败前保留已执行文件副作用。"""
        from app.agent.harness.context.messages import build_snapshot
        backend = build_backend(principal, skills_dir=settings.skills_dir,
                                shell_timeout=settings.agent.execution.shell_timeout, role="tutor")
        self.inputs.append(messages)
        self.principals.append(principal)
        self.started.set()
        if not (principal.workspace_dir / "output/demo.md").exists():
            await backend.awrite("/output/demo.md", "# Demo\nHello Mentorly")
        if self.release is not None:
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                yield RunOutcome(status="cancelled", error="任务已停止", snapshot=await build_snapshot(messages))
                return
        yield StreamEvent("progress", {
            "type": "progress", "agent": "tutor", "phase": "tool", "name": "write_file",
            "call_id": "c1", "state": "running", "elapsed_ms": 0,
            "args": {"file_path": "/output/demo.md", "content": "代码" * 150 + "…"},
        })
        yield StreamEvent(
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
            yield RunOutcome(
                status="failed",
                error="模拟运行失败",
                partial_text="未完成的正文",
                snapshot=await build_snapshot(messages),
            )
            return
        if enable_thinking:
            yield StreamEvent("thinking", {"text": "供应商思考", "call_id": "m1"})
        final = AIMessage(
            content="完整回答", id="native-final", response_metadata={"native": True}
        )
        yield StreamEvent("message", {"text": "完整回答", "call_id": "m1"})
        yield RunOutcome(
            status=STATUS_COMPLETED,
            final_message=final,
            snapshot=await build_snapshot([*messages, final]),
        )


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


async def test_tool_history_reads_events_for_linked_answer(
    db_session: AsyncSession, temp_roots: tuple[Path, Path],
) -> None:
    """历史直接从关联运行的 timeline JSON 读取有序事件，无需额外事件表查询。"""
    conv = await repo.create_conversation(db_session, "u")
    answer = Message(conversation_id=conv.id, role="assistant", content=[{"type": "text", "text": "结束"}])
    db_session.add(answer)
    await db_session.flush()
    event = {"type": "progress", "phase": "tool", "agent": "worker", "parent_call_id": "p1",
             "name": "read_file", "call_id": "shared", "state": "completed", "result": "结果"}
    run = AgentRun(
        user_id="u",
        conversation_id=conv.id,
        assistant_message_id=answer.id,
        status="completed",
        timeline=[
            {"name": "message", "data": {"text": "结束", "call_id": "m1"}},
            {"name": "progress", "data": event},
        ],
    )
    db_session.add(run)
    await db_session.flush()
    rows = await chat_service.list_messages(db_session, conv.id, "u")
    assert rows[0].run_id == run.id
    assert [item["name"] for item in rows[0].events] == ["message", "progress"]
    assert rows[0].events[1]["data"] == event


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
            json={'action': 'send', 'content': [{'type': 'text', 'text': "写文件"}], 'enable_thinking': thinking},
        )
        assert response.status_code == 200
        events = parse_sse(response.text)
        assert events[-1][0] == "done" and events[-1][1]["status"] == "completed"
        assert any(event == "thinking" for event, _ in events) == thinking
        assert {event for event, _ in events}.isdisjoint({"tool_start", "tool_end"})
        rows = (await client.get(url + "/messages", headers=headers)).json()["data"]
        assert [row["role"] for row in rows] == ["user", "assistant"]
        steps = [event["data"] for event in rows[-1]["events"] if event["name"] == "progress"]
        assert steps[-1]["state"] == "completed" and isinstance(steps[0]["args"], dict)
        assert steps[0]["args"]["content"].endswith("…")
        assert not any(event["name"] == "thinking" for event in rows[-1]["events"])
        files = (await client.get(url + "/outputs", headers=headers)).json()["data"]
        assert [item["name"] for item in files] == ["demo.md"]
        assert not any(event == "artifact_created" for event, _ in events)
        assert (
            await client.get(files[0]["download_url"], headers=headers)
        ).text == "# Demo\nHello Mentorly"
        await run_to_end(client, url + "/runs", headers=headers, json={'action': 'send', 'content': [{'type': 'text', 'text': "追问"}]})
        assert agent.inputs[-1][-2].id == "native-final"
        async with AsyncSession(test_engine) as session:
            stored = await session.get(Conversation, conv)
            metadata = stored.context_messages[-1]["data"]["response_metadata"]
        assert metadata["native"] is True
        assert stored.context_tokens > 0 and metadata["native"] is True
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
            """生成实际可解析文件，经过同一个显式发布工具后再完成回答。"""
            from app.agent.harness.context.messages import build_snapshot
            output = principal.workspace_dir / "output"
            output.mkdir(parents=True, exist_ok=True)
            video = output / "演示.mp4"
            await asyncio.to_thread(subprocess.run, [ffmpeg, "-v", "error", "-f", "lavfi", "-i", "color=c=black:s=32x32:d=0.2", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(video)], check=True, capture_output=True, timeout=10)
            document = output / "讲义.pdf"
            with fitz.open() as pdf:
                page = pdf.new_page()
                page.insert_text((72, 72), "A real document")
                pdf.save(document)
            self.published.set()
            await self.release.wait()
            final = AIMessage(content="视频与讲义已完成", id="media-final")
            yield StreamEvent("message", {"text": "视频与讲义已完成", "call_id": "final"})
            yield RunOutcome(status=STATUS_COMPLETED, final_message=final, snapshot=await build_snapshot([*messages, final]))

    agent = MediaAgent()
    async with make_test_client(agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1]) as client:
        headers = await login(client)
        conversation = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        base = f"/api/v1/conversations/{conversation}"
        started = await client.post(base + "/runs", headers=headers, json={'action': 'send', 'content': [{'type': 'text', 'text': "制作视频和讲义"}]})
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
        await run_to_end(client, url + "/runs", headers=headers, json={'action': 'send', 'content': [{'type': 'text', 'text': "原问题"}]})
        before = (await client.get(url + "/messages", headers=headers)).json()["data"]
        original_outputs = (await client.get(url + "/outputs", headers=headers)).json()["data"]
        assert [item["name"] for item in original_outputs] == ["demo.md"]
        agent.fail = failed
        events = parse_sse((await run_to_end(client, url + "/runs", headers=headers, json={"action": "regenerate"})).text)
        after = (await client.get(url + "/messages", headers=headers)).json()["data"]
        assert len(after) == 2 and len(agent.inputs[-1]) == 1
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

    monkeypatch.setattr(RunService, "save_run_result", fail)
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
                    json={'action': 'send', 'content': [{'type': 'text', 'text': "问题"}]},
                )
            ).text
        )
        assert events[-1][0] == "error" and all(name != "done" for name, _ in events)
        history = (await client.get(f"/api/v1/conversations/{conv}/messages", headers=headers)).json()["data"]
        assert len(history) == 2 and history[-1]["status"] == "failed"
        assert history[-1]["content"] == [{"type": "text", "text": "完整回答"}]
        assert history[-1]["error"] == events[-1][1]["message"]


async def test_disconnected_observer_does_not_cancel_and_explicit_stop_saves(
    db_session: AsyncSession, test_engine: Any, temp_roots: tuple[Path, Path]
) -> None:
    """观察者退出后运行继续；显式停止才清理并保存取消结果。"""
    agent = ScriptAgent()
    agent.release = asyncio.Event()
    agent.cfg = replace(settings, chat_workspace_dir=temp_roots[0], memory_dir=temp_roots[1])
    service = RunService(agent=agent)
    conv = await repo.create_conversation(db_session, "u", "测试")
    await db_session.commit()
    run = await service.start_run(db_session, user_id="u", conversation_id=conv.id,
                                  payload=SendRunReq(action="send", content=[{"type": "text", "text": "问题"}]))
    await agent.started.wait()
    observer = service.events(await service.get_run("u", run.id), 0)
    await anext(observer)
    await observer.aclose()
    assert (await service.get_run("u", run.id)).status == "running"
    with pytest.raises(ConversationBusyError):
        await service.start_run(db_session, user_id="u", conversation_id=conv.id,
                                payload=SendRunReq(action="send", content=[{"type": "text", "text": "冲突"}]))
    other = RunService(agent=agent)
    async with AsyncSession(test_engine, expire_on_commit=False) as other_session:
        with pytest.raises(ConversationBusyError):
            await other.start_run(other_session, user_id="u", conversation_id=conv.id,
                                 payload=SendRunReq(action="send", content=[{"type": "text", "text": "数据库互斥"}]))
        with pytest.raises(ConversationBusyError):
            await chat_service.delete_conversation(other_session, conv.id, "u")
    stopped = await service.cancel_run("u", run.id)
    assert stopped.status == "cancelled" and not service._tasks
    async with AsyncSession(test_engine) as session:
        rows = list((await session.exec(select(Message).where(Message.conversation_id == conv.id))).all())
        assert rows[-1].status == "cancelled"
        assert (await session.get(Conversation, conv.id)).context_messages[-1]["type"] == "human"


async def test_profile_sync_failure_does_not_reclassify_committed_answer(
    test_engine: Any,
    temp_roots: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    log_messages: list[str],
) -> None:
    """对话提交后画像失败只记录独立错误，不把已保存消息标为失败。"""
    from app.services import profile as profile

    class Updating(ScriptAgent):
        """模拟 Agent 在对话中更新画像文件。"""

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
            """更新文件后执行原有脚本响应。"""
            (principal.memory_dir / "AGENTS.md").write_text("修改后的记忆")
            async for event in super().stream_run(
                messages,
                principal=principal,
                enable_thinking=enable_thinking,
                find_attachments=find_attachments,
                resolve_attachment=resolve_attachment,
                enable_checkpoint=enable_checkpoint,
            ):
                yield event

    async def fail(*args: Any, **kwargs: Any) -> Any:
        """模拟独立画像数据库故障。"""
        raise RuntimeError("profile unavailable")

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
                    json={'action': 'send', 'content': [{'type': 'text', 'text': "问题"}]},
                )
            ).text
        )
        assert events[-1][0] == "done" and events[-1][1]["status"] == "completed"

    text = "\n".join(log_messages)
    assert "画像同步未完成，已提交的对话结果保留" in text
    assert "profile unavailable" in text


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
        await run_to_end(client, url + "/runs", headers=headers, json={'action': 'send', 'content': [{'type': 'text', 'text': "原问题"}]})
        before = (await client.get(url + "/messages", headers=headers)).json()["data"]

        save = RunService.save_run_result

        async def fail(self: RunService, *args: Any, **kwargs: Any) -> Any:
            """在删除旧回答并写入新回答后模拟失败，验证整笔事务回滚。"""
            await save(self, *args, **kwargs)
            raise RuntimeError("transaction failed")

        monkeypatch.setattr(RunService, "save_run_result", fail)
        events = parse_sse((await run_to_end(client, url + "/runs", headers=headers, json={"action": "regenerate"})).text)
        assert events[-1][0] == "error" and all(name != "done" for name, _ in events)
        assert (await client.get(url + "/messages", headers=headers)).json()["data"] == before


async def test_preparation_failure_keeps_existing_context_metrics(
    db_session: AsyncSession, test_engine: Any, temp_roots: tuple[Path, Path]
) -> None:
    """没有新的实际请求时，不用默认统计覆盖已有有效上下文。"""
    from app.agent.harness.context.messages import dump_messages

    conv = await repo.create_conversation(db_session, "u", "统计保留")
    conv.context_messages = dump_messages([HumanMessage(content="上轮输入")])
    conv.context_tokens = 314
    conv.context_breakdown = {"user": 314}
    db_session.add(conv)
    await db_session.commit()
    agent = ScriptAgent()
    agent.cfg = replace(settings, chat_workspace_dir=temp_roots[0], memory_dir=temp_roots[1])
    service = RunService(agent=agent)
    question = await repo.save_user_turn(db_session, conv, content=[{"type": "text", "text": "问题"}])
    run = AgentRun(user_id="u", conversation_id=conv.id, user_message_id=question.id)
    db_session.add(run)
    await db_session.commit()
    outcome = RunOutcome(status="failed", error="准备失败")
    await service.save_run_result(
        db_session,
        user_id="u",
        conversation_id=conv.id,
        user_message_id=question.id,
        action="send",
        outcome=outcome,
        run_id=run.id,
    )
    await db_session.commit()
    async with AsyncSession(test_engine) as session:
        restored = await session.get(Conversation, conv.id)
        assert restored.context_tokens == 314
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


@pytest.mark.parametrize("stage", ["磁盘", "数据库"])
async def test_finalization_errors_report_exact_operation(
    test_engine: Any, temp_roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
    log_messages: list[str], stage: str,
) -> None:
    """结果保存失败必须明确报告来源，不能发送已完成终态。"""
    async def fail(*args: Any, **kwargs: Any) -> None:
        """为保存阶段注入不同的真实存储异常。"""
        raise PermissionError("目标文件权限不足") if stage == "磁盘" else ConnectionRefusedError("数据库拒绝连接")
    monkeypatch.setattr(RunService, "save_run_result", fail)
    async with make_test_client(agent=ScriptAgent(), workspace_root=temp_roots[0], memory_root=temp_roots[1]) as client:
        headers = await login(client)
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        response = await run_to_end(client, f"/api/v1/conversations/{conv}/runs", headers=headers, json={'action': 'send', 'content': [{'type': 'text', 'text': "问题"}]})
        events = parse_sse(response.text)
        assert all(name != "done" for name, _ in events)
        assert any(name == "error" and "保存对话结果失败" in data["message"] for name, data in events)
        assert any("结果保存未完成" in line for line in log_messages)


@pytest.mark.parametrize("failed", [False, True])
async def test_message_reload_keeps_run_diagnostics(
    test_engine: Any, temp_roots: tuple[Path, Path], failed: bool,
) -> None:
    """运行结束后重新读取消息，运行编号和错误说明仍能关联后台日志。"""
    agent = ScriptAgent()
    agent.fail = failed
    async with make_test_client(agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1]) as client:
        headers = await login(client)
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        started = await client.post(
            f"/api/v1/conversations/{conv}/runs",
            headers=headers,
            json={"action": "send", "content": [{"type": "text", "text": "测试运行定位"}]},
        )
        assert started.status_code == 202
        run_id = started.json()["data"]["id"]
        assert (await client.get(f"/api/v1/conversations/{conv}/runs/latest", headers=headers)).status_code == 404
        await client.get(f"/api/v1/runs/{run_id}/events", headers=headers)
        run = (await client.get(f"/api/v1/runs/{run_id}", headers=headers)).json()["data"]
        messages = (await client.get(f"/api/v1/conversations/{conv}/messages", headers=headers)).json()["data"]
    answer = messages[-1]
    assert answer["run_id"] == run["id"]
    assert answer["status"] == ("failed" if failed else "completed")
    assert answer["error"] == run["error"]
    assert bool(answer["error"]) is failed


@pytest.mark.parametrize("kind", ["image", "file"])
async def test_attachment_only_input_keeps_content_order_and_paths(
    test_engine: Any, temp_roots: tuple[Path, Path], kind: str,
) -> None:
    """图片和文档可单独发送；内容块、模型快照及数据库只保留路径。"""
    import hashlib
    from io import BytesIO
    from PIL import Image
    from app.models import Attachment

    if kind == "image":
        image = BytesIO()
        Image.new("RGB", (4, 4), "red").save(image, format="PNG")
        data, filename = image.getvalue(), "image.png"
    else:
        data, filename = b"# Notes\nFile-only input", "notes.md"
    agent = ScriptAgent()
    async with make_test_client(agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1]) as client:
        headers = await login(client)
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        uploaded = await client.post(
            "/api/v1/attachments", headers=headers,
            data={"conversation_id": conv, "sha256": hashlib.sha256(data).hexdigest()},
            files={"file": (filename, data)},
        )
        assert uploaded.status_code == 200
        attachment = uploaded.json()["data"]
        content = [{"type": kind, "attachment_id": attachment["id"]}]
        response = await run_to_end(client, f"/api/v1/conversations/{conv}/runs", headers=headers,
                                    json={"action": "send", "content": content})
        assert parse_sse(response.text)[-1][1]["status"] == "completed"
        history = (await client.get(f"/api/v1/conversations/{conv}/messages", headers=headers)).json()["data"]
        assert history[0]["content"][0]["type"] == kind
        assert history[0]["content"][0]["attachment"]["filename"] == filename
        async with AsyncSession(test_engine) as session:
            original = await session.get(Attachment, attachment["id"])
            conversation = await session.get(Conversation, conv)
            assert original.stored.startswith("attachments/")
            assert "base64" not in json.dumps(conversation.context_messages)
            assert "text" not in original.model_dump()
            assert all(block["type"] != "text" for block in history[0]["content"])

async def test_history_usage_only_fills_final_assistant_once_from_gateway(
    test_engine: Any, temp_roots: tuple[Path, Path],
) -> None:
    """历史列表只为每个 Run 的唯一最终助手消息填充一次 ModelGate 累计 Usage。"""
    from app.agent.runtime.model_gate import get_default_model_runtime
    from app.models import Message as MessageRow
    from tests.token_support import FakeTokenClient

    runtime = get_default_model_runtime()
    token_client = runtime.client
    assert isinstance(token_client, FakeTokenClient)
    agent = ScriptAgent()
    async with make_test_client(agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1]) as client:
        headers = await login(client)
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        run_ids: list[str] = []
        for text in ("第一问", "第二问"):
            accepted = await client.post(
                f"/api/v1/conversations/{conv}/runs", headers=headers,
                json={"action": "send", "content": [{"type": "text", "text": text}]},
            )
            run_id = accepted.json()["data"]["id"]
            run_ids.append(run_id)
            await client.get(f"/api/v1/runs/{run_id}/events", headers=headers)
        usage_one = {
            "model_calls": 2, "pending_calls": 0, "unknown_calls": 0,
            "input_tokens": 100, "output_tokens": 20, "total_tokens": 120,
            "cached_tokens": 10, "complete": True, "usage_source": "provider",
        }
        usage_two = {
            "model_calls": 3, "pending_calls": 0, "unknown_calls": 0,
            "input_tokens": 200, "output_tokens": 30, "total_tokens": 230,
            "cached_tokens": 0, "complete": True, "usage_source": "estimated",
        }
        token_client.usage_by_run = {run_ids[0]: usage_one, run_ids[1]: usage_two}
        # 插入一条不属于任何 Run 的助手消息，不得被填充 Usage。
        async with AsyncSession(test_engine, expire_on_commit=False) as session:
            extra = MessageRow(
                conversation_id=conv, role="assistant",
                content=[{"type": "text", "text": "无运行归属"}], status="completed",
            )
            session.add(extra)
            await session.commit()
            extra_id = extra.id
        history = (await client.get(f"/api/v1/conversations/{conv}/messages", headers=headers)).json()["data"]
        users = [row for row in history if row["role"] == "user"]
        assistants = [row for row in history if row["role"] == "assistant"]
        assert all(row["usage"] is None for row in users)
        assert all("tokens" not in row for row in history)
        by_run = {row["run_id"]: row for row in assistants if row["run_id"]}
        assert by_run[run_ids[0]]["usage"] == usage_one
        assert by_run[run_ids[1]]["usage"] == usage_two
        assert sum(row["usage"] is not None for row in history) == 2
        extra_row = next(row for row in history if row["id"] == extra_id)
        assert extra_row["usage"] is None
        batch_records = [r for r in token_client.requests if r["method"] == "usage_for_runs"]
        assert batch_records and set(batch_records[-1]["run_ids"]) == set(run_ids)


class UsageStreamAgent(ScriptAgent):
    """在回答前发送一次标准模型 Usage 事件的脚本 Agent。"""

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
        """输出模型调用结束通知、正文与完成终态；Usage 只由服务层向网关查询。"""
        from app.agent.harness.context.messages import build_snapshot

        self.started.set()
        yield StreamEvent("usage", {
            "type": "usage", "agent": "tutor", "call_id": "physical-call-1",
        })
        final = AIMessage(content="用量回答", id="final-usage")
        yield StreamEvent("message", {"text": "用量回答", "call_id": "m-usage"})
        yield RunOutcome(
            status=STATUS_COMPLETED,
            final_message=final,
            snapshot=await build_snapshot([*messages, final]),
        )


@pytest.mark.parametrize("gateway_down", [False, True])
async def test_sse_usage_forwards_standard_usage_and_queries_cumulative_with_degrade(
    test_engine: Any, temp_roots: tuple[Path, Path], gateway_down: bool,
    log_messages: list[str],
) -> None:
    """SSE usage 只推送 ModelGate 的 RunUsage；网关不可用时跳过该事件，done 不伪造且历史仍可读。"""
    from app.agent.runtime.model_gate import ModelGateError, get_default_model_runtime
    from tests.token_support import FakeTokenClient

    runtime = get_default_model_runtime()
    token_client = runtime.client
    assert isinstance(token_client, FakeTokenClient)
    usage_summary = {
        "model_calls": 2, "pending_calls": 0, "unknown_calls": 0,
        "input_tokens": 9, "output_tokens": 3, "total_tokens": 12,
        "cached_tokens": 1, "complete": True, "usage_source": "mixed",
    }
    token_client.default_usage = usage_summary
    if gateway_down:
        token_client.usage_error = ModelGateError("usage gateway unavailable")
    agent = UsageStreamAgent()
    async with make_test_client(agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1]) as client:
        headers = await login(client)
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        response = await run_to_end(
            client, f"/api/v1/conversations/{conv}/runs", headers=headers,
            json={"action": "send", "content": [{"type": "text", "text": "查询用量"}]},
        )
        events = parse_sse(response.text)
        usage_frames = [data for name, data in events if name == "usage"]
        done = next(data for name, data in events if name == "done")
        if gateway_down:
            assert usage_frames == []
            assert done["total_tokens"] is None and done["model_calls"] is None
            assert done["usage_complete"] is False
        else:
            assert len(usage_frames) == 1
            assert {key: usage_frames[0][key] for key in ("agent", "call_id", "usage")} == {
                "agent": "tutor", "call_id": "physical-call-1", "usage": usage_summary,
            }
            assert "cumulative_usage" not in usage_frames[0]
            assert done["total_tokens"] == 12 and done["model_calls"] == 2
            assert done["usage_source"] == "mixed" and done["usage_complete"] is True
        history = (await client.get(f"/api/v1/conversations/{conv}/messages", headers=headers)).json()["data"]
        assert len(history) == 2
        if gateway_down:
            assert history[-1]["usage"] is None
        else:
            assert history[-1]["usage"] == usage_summary
    if gateway_down:
        text = "\n".join(log_messages)
        assert "读取运行用量失败" in text and "批量读取运行用量失败" in text
        assert "usage gateway unavailable" in text

async def test_run_responses_fill_gateway_usage_and_degrade_when_unavailable(
    test_engine: Any, temp_roots: tuple[Path, Path],
) -> None:
    """start/get/cancel 响应按 run_id 查询并填充 RunUsage，网关异常时降级为 null。"""
    from app.agent.runtime.model_gate import ModelGateError, get_default_model_runtime
    from tests.token_support import FakeTokenClient

    runtime = get_default_model_runtime()
    token_client = runtime.client
    assert isinstance(token_client, FakeTokenClient)
    usage_summary = {
        "model_calls": 1, "pending_calls": 0, "unknown_calls": 0,
        "input_tokens": 4, "output_tokens": 2, "total_tokens": 6,
        "cached_tokens": 0, "complete": True, "usage_source": "estimated",
    }
    token_client.default_usage = usage_summary
    async with make_test_client(
        agent=ScriptAgent(), workspace_root=temp_roots[0], memory_root=temp_roots[1],
    ) as client:
        headers = await login(client)
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        accepted = await client.post(
            f"/api/v1/conversations/{conv}/runs", headers=headers,
            json={"action": "send", "content": [{"type": "text", "text": "运行响应用量"}]},
        )
        started = accepted.json()["data"]
        assert started["usage"] == usage_summary
        run_id = started["id"]
        await client.get(f"/api/v1/runs/{run_id}/events", headers=headers)
        fetched = (await client.get(f"/api/v1/runs/{run_id}", headers=headers)).json()["data"]
        assert fetched["usage"] == usage_summary
        stopped = (await client.post(f"/api/v1/runs/{run_id}/cancel", headers=headers)).json()["data"]
        assert stopped["usage"] == usage_summary
        token_client.usage_error = ModelGateError("gateway down")
        assert (await client.get(f"/api/v1/runs/{run_id}", headers=headers)).json()["data"]["usage"] is None
        assert (
            await client.post(f"/api/v1/runs/{run_id}/cancel", headers=headers)
        ).json()["data"]["usage"] is None
