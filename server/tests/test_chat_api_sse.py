"""HTTP/SSE 契约：发送、历史事实、序号续读、终态补帧与前端串行提交约定。"""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
import re
from pathlib import Path
from typing import Any

import pytest
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.agent.execution.contracts import LiveEvent, PersistMessage, RunResult
from app.agent.execution.history import build_history
from app.chat_records import text_blocks
from app.config.config import settings
from app.models import AgentRun, Attachment, Conversation, Message
from tests.conftest import make_test_client, run_to_end




class _FakeRun:
    """假 Agent 的本轮流：提供初始上下文快照并包装脚本生成器。"""

    def __init__(self, stream_factory: Any) -> None:
        self._stream_factory = stream_factory
        self.context_snapshot = {
            "model": "test/model",
            "phase": "estimate",
            "estimated": True,
            "input_tokens": 12,
            "output_tokens": 0,
            "input_budget": 1000,
            "context_window": 1200,
            "overflow": False,
            "breakdown": [],
        }

    async def stream(self):
        """逐条产出脚本生成器的事件。"""
        async for item in self._stream_factory():
            yield item


class HttpScriptAgent:
    """隔离模型外呼，按测试开关发送实时事件、完成消息与等待信号。"""

    enabled = True
    cfg = settings

    def __init__(self) -> None:
        self.gate: asyncio.Event | None = None
        self.started = asyncio.Event()

    @asynccontextmanager
    async def create_run(self, history: Any, *, principal: Any, text_budget: int, **kwargs: Any):
        """创建假本轮 Agent，脚本不依赖真实模型与历史消息。"""
        async def stream():
            self.started.set()
            if self.gate is not None:
                try:
                    await self.gate.wait()
                except asyncio.CancelledError:
                    yield RunResult("cancelled", "任务已停止")
                    return
            yield LiveEvent("thinking", {"text": "思考", "call_id": "m1"})
            yield LiveEvent("message", {"text": "回答", "call_id": "m1"})
            yield PersistMessage(role="assistant", content_blocks=text_blocks("回答"))
            yield RunResult("completed")

        yield _FakeRun(stream)


class ScriptAgent:
    """保留真实文件与数据库链路，提供可控失败、取消与输入记录的测试 Agent。"""

    enabled = True
    cfg = settings

    def __init__(self) -> None:
        self.inputs: list[list[Any]] = []
        self.principals: list[Any] = []
        self.fail = False
        self.started = asyncio.Event()
        self.release: asyncio.Event | None = None

    @asynccontextmanager
    async def create_run(self, history: Any, *, principal: Any, text_budget: int, **kwargs: Any):
        """记录主上下文并创建可控的假本轮 Agent。"""
        messages = await build_history(
            history, workspace_dir=principal.workspace_dir,
            text_budget=text_budget, vision=False,
        )

        async def stream():
            from app.agent.sandbox import SandboxPolicy, build_backend

            self.inputs.append(messages)
            self.principals.append(principal)
            self.started.set()
            backend = build_backend(
                SandboxPolicy.from_settings(principal, self.cfg),
                shell_timeout=self.cfg.agent.execution.shell_timeout,
            )
            await backend.awrite("/output/demo.md", "# Demo\nHello Mentorly")
            if self.release is not None:
                try:
                    await self.release.wait()
                except asyncio.CancelledError:
                    yield RunResult("cancelled", "任务已停止")
                    return
            yield LiveEvent("progress", {
                "type": "progress", "phase": "tool", "name": "write_file",
                "call_id": "c1", "state": "running", "elapsed_ms": 0,
                "args": {"file_path": "/output/demo.md", "content": "代码" * 150 + "…"},
            })
            yield LiveEvent("progress", {
                "type": "progress", "phase": "tool", "name": "write_file",
                "call_id": "c1", "state": "completed", "elapsed_ms": 1, "result": "已保存",
            })
            if self.fail:
                yield LiveEvent("message", {"text": "未完成的正文", "call_id": "m1"})
                yield RunResult("failed", "模拟运行失败", draft_text="未完成的正文")
                return
            yield LiveEvent("message", {"text": "完整回答", "call_id": "m1"})
            yield PersistMessage(role="assistant", content_blocks=text_blocks("完整回答"))
            yield RunResult("completed")

        yield _FakeRun(stream)


def parse_sse(raw: str) -> list[tuple[str, dict[str, Any]]]:
    """解析完整响应中的业务 SSE 帧，忽略 id 字段与结束帧。"""
    frames: list[tuple[str, dict[str, Any]]] = []
    for block in raw.split("\n\n"):
        event = ""
        data_lines: list[str] = []
        for line in block.splitlines():
            if line.startswith("event: "):
                event = line[7:]
            elif line.startswith("data: "):
                data_lines.append(line[6:])
        if event and event != "end" and data_lines:
            frames.append((event, json.loads("\n".join(data_lines))))
    return frames


async def login(client: Any, email: str = "test@example.com") -> dict[str, str]:
    """通过真实注册接口取得 Bearer 身份。"""
    response = await client.post(
        "/api/v1/auth/register",
        json={"username": "Tester", "email": email, "password": "password123"},
    )
    return {"Authorization": "Bearer " + response.json()["data"]["token"]}


@pytest.mark.asyncio
async def test_http_send_stream_and_history(test_engine: Any, temp_roots: tuple[Path, Path]) -> None:
    agent = HttpScriptAgent()
    async with make_test_client(
        agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1],
    ) as client:
        headers = await login(client)
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        started = await client.post(
            f"/api/v1/conversations/{conv}/runs",
            headers=headers,
            json={"action": "send", "content": [{"type": "text", "text": "你好"}], "reasoning": "off"},
        )
        assert started.status_code == 202
        run_id = started.json()["data"]["id"]
        stream = await client.get(f"/api/v1/runs/{run_id}/events?after=0", headers=headers)
        assert stream.status_code == 200
        assert "event: thinking" in stream.text
        assert "event: message" in stream.text
        assert "event: end" in stream.text
        assert "event: done" not in stream.text
        assert re.search(r"(^|\n)id: \d+", stream.text)
        assert "cursor" not in stream.text
        history = (await client.get(
            f"/api/v1/conversations/{conv}/messages", headers=headers,
        )).json()["data"]
        assert [(row["role"], row["content_blocks"][0]["text"]) for row in history] == [
            ("user", "你好"), ("assistant", "回答"),
        ]
        assert all("思考" not in str(row["content_blocks"]) for row in history)
        assert "events" not in history[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {"action": "send", "content": [{"type": "text", "text": "q"}]},
        {"action": "send", "content": [{"type": "text", "text": "q"}], "reasoning": "xhigh"},
        {"action": "send", "content": [{"type": "text", "text": "q"}], "reasoning": "off", "llm_options": {}},
        {"action": "send", "content": [{"type": "text", "text": "q"}], "reasoning": "off", "unknown": True},
        {"action": "send", "content": [], "reasoning": "off"},
        {"action": "send", "content": [{"type": "text", "text": "   "}], "reasoning": "off"},
        {"action": "send", "content": [{"type": "file", "attachment_id": "  "}], "reasoning": "off"},
    ],
    ids=[
        "missing-reasoning", "legacy-xhigh", "legacy-llm-options", "unknown-field",
        "empty-content", "blank-text", "blank-attachment-id",
    ],
)
async def test_run_rejects_missing_reasoning_and_legacy_fields(
    test_engine: Any, temp_roots: tuple[Path, Path], payload: dict[str, Any],
) -> None:
    """运行请求必须携带规范思考模式，拒绝缺失、旧伪档位、旧 llm_options 和未知字段。"""
    async with make_test_client(
        agent=HttpScriptAgent(), workspace_root=temp_roots[0], memory_root=temp_roots[1],
    ) as client:
        headers = await login(client)
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        response = await client.post(
            f"/api/v1/conversations/{conv}/runs", headers=headers, json=payload,
        )
        assert response.status_code == 400, response.text


@pytest.mark.asyncio
async def test_events_access_errors(test_engine: Any, temp_roots: tuple[Path, Path]) -> None:
    agent = HttpScriptAgent()
    async with make_test_client(
        agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1],
    ) as client:
        headers = await login(client)
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        run = (await client.post(
            f"/api/v1/conversations/{conv}/runs",
            headers=headers,
            json={"action": "send", "content": [{"type": "text", "text": "q"}], "reasoning": "off"},
        )).json()["data"]
        other = await login(client, "other@example.com")
        denied = await client.get(f"/api/v1/runs/{run['id']}/events", headers=other)
        assert denied.status_code == 404
        assert denied.headers["content-type"].startswith("application/json")


@pytest.mark.asyncio
async def test_expired_stream_still_yields_end(test_engine: Any, temp_roots: tuple[Path, Path]) -> None:
    agent = HttpScriptAgent()
    async with make_test_client(
        agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1],
    ) as client:
        headers = await login(client)
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        run = (await client.post(
            f"/api/v1/conversations/{conv}/runs",
            headers=headers,
            json={"action": "send", "content": [{"type": "text", "text": "q"}], "reasoning": "off"},
        )).json()["data"]
        await client.get(f"/api/v1/runs/{run['id']}/events", headers=headers)
        response = await client.get(f"/api/v1/runs/{run['id']}/events", headers=headers)
        assert "event: end" in response.text
        assert '"status": "completed"' in response.text


@pytest.mark.asyncio
async def test_parallel_start_does_not_use_backend_lock(
    test_engine: Any, temp_roots: tuple[Path, Path],
) -> None:
    """运行提交不设后端并发锁；前端负责串行操作，取消接口逐一清理活动任务。"""
    agent = HttpScriptAgent()
    agent.gate = asyncio.Event()
    async with make_test_client(
        agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1],
    ) as client:
        headers = await login(client)
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        body = {"action": "send", "content": [{"type": "text", "text": "q"}], "reasoning": "off"}
        first, second = await asyncio.gather(
            client.post(f"/api/v1/conversations/{conv}/runs", headers=headers, json=body),
            client.post(f"/api/v1/conversations/{conv}/runs", headers=headers, json=body),
        )
        assert [first.status_code, second.status_code] == [202, 202]
        run_ids = [first.json()["data"]["id"], second.json()["data"]["id"]]
        for run_id in run_ids:
            cancelled = await client.post(f"/api/v1/runs/{run_id}/cancel", headers=headers)
            assert cancelled.json()["data"]["status"] == "cancelled"


@pytest.mark.asyncio
async def test_delete_conversation_purges_rows_and_workspace(
    test_engine: Any, temp_roots: tuple[Path, Path],
) -> None:
    """删除会话立即移除关联记录与工作区目录，且不影响其他会话和用户边界。"""
    agent = ScriptAgent()
    async with make_test_client(
        agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1],
    ) as client:
        headers = await login(client)
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        other_conv = (await client.post(
            "/api/v1/conversations", headers=headers,
        )).json()["data"]["id"]
        data = b"# notes"
        uploaded = await client.post(
            "/api/v1/attachments",
            headers=headers,
            data={"conversation_id": conv},
            files={"file": ("notes.md", data)},
        )
        assert uploaded.status_code == 200
        attachment_id = uploaded.json()["data"]["id"]
        completed = await run_to_end(
            client,
            f"/api/v1/conversations/{conv}/runs",
            headers=headers,
            json={
                "action": "send",
                "content": [
                    {"type": "text", "text": "读取附件"},
                    {"type": "file", "attachment_id": attachment_id},
                ],
                "reasoning": "off",
            },
        )
        assert completed.status_code == 200
        user_id = agent.principals[0].user_id
        conv_dir = temp_roots[0] / user_id / conv
        other_dir = temp_roots[0] / user_id / other_conv
        other_dir.mkdir(parents=True, exist_ok=True)
        (other_dir / "keep.txt").write_text("keep", encoding="utf-8")
        assert conv_dir.exists()

        other_headers = await login(client, "other@example.com")
        denied = await client.delete(f"/api/v1/conversations/{other_conv}", headers=other_headers)
        assert denied.status_code == 404
        assert (other_dir / "keep.txt").exists()

        deleted = await client.delete(f"/api/v1/conversations/{conv}", headers=headers)
        assert deleted.status_code == 200
        async with AsyncSession(test_engine, expire_on_commit=False) as session:
            assert await session.get(Conversation, conv) is None
            for model in (Message, Attachment, AgentRun):
                rows = (await session.exec(
                    select(model).where(model.conversation_id == conv)
                )).all()
                assert rows == []
            assert await session.get(Conversation, other_conv) is not None
        assert not conv_dir.exists()
        assert (other_dir / "keep.txt").read_text(encoding="utf-8") == "keep"
        missing = await client.get(f"/api/v1/conversations/{conv}/messages", headers=headers)
        assert missing.status_code == 404
