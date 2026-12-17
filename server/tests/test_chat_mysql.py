"""在临时 MySQL 库验证真实聊天契约、外键和事务回滚。"""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from langchain_core.messages import AIMessage, BaseMessage
from sqlalchemy import inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlmodel import SQLModel, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core import database as db
from app.agent.runtime.contracts import AgentOutput, ChatPrincipal, RunOutcome, STATUS_COMPLETED, StreamEvent
from app.services.runs import RunService
from app.core.config import settings
from app.models import AgentRun, Attachment, Conversation, Message
from tests.conftest import make_test_client
from tests.test_chat_api_sse import parse_sse


@pytest_asyncio.fixture()
async def mysql_engine(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[AsyncEngine]:
    """使用配置的 MySQL 连接新建隔离库，测试后只删除本次临时库。"""
    if os.getenv("CHAT_MYSQL_TEST") != "1":
        pytest.skip("设置 CHAT_MYSQL_TEST=1 才运行隔离 MySQL 测试")
    url = make_url(settings.db_url)
    name = "chat_test_" + uuid4().hex
    admin = create_async_engine(url)
    engine = create_async_engine(url.set(database=name))
    try:
        async with admin.begin() as connection:
            await connection.execute(text(f"CREATE DATABASE `{name}` CHARACTER SET utf8mb4"))
        async with engine.begin() as connection:
            await connection.run_sync(SQLModel.metadata.create_all)
        monkeypatch.setattr(db, "engine", engine)
        yield engine
    finally:
        await engine.dispose()
        async with admin.begin() as connection:
            await connection.execute(text(f"DROP DATABASE IF EXISTS `{name}`"))
        await admin.dispose()


class ImageAgent:
    """保留原图路径的运行替身，用于验证数据库契约而非模型识图能力。"""

    enabled = True
    cfg = settings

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
        """保存输入快照并按顺序发工具及正文事件。"""
        from app.agent.harness.context.messages import build_snapshot
        final = AIMessage(content="看到了图片")
        for state in ("running", "completed"):
            yield StreamEvent("progress", {
                "phase": "tool", "agent": "tutor", "call_id": "review-1",
                "name": "review", "state": state, "args": {"image_url": "/attachments/a.png"},
            })
        yield StreamEvent("message", {"text": "看到了图片", "call_id": "answer"})
        yield RunOutcome(status=STATUS_COMPLETED, final_message=final, snapshot=await build_snapshot([*messages, final]))


async def test_mysql_image_history_and_atomic_result(
    mysql_engine: AsyncEngine, temp_roots: tuple[Path, Path],
) -> None:
    """图片路径入库、历史按事件回放，重生成替换外键，异常事务整体回滚。"""
    from io import BytesIO
    import hashlib
    from PIL import Image

    buffer = BytesIO()
    Image.new("RGB", (8, 8), "red").save(buffer, format="PNG")
    data = buffer.getvalue()
    agent = ImageAgent()
    async with make_test_client(
        agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1],
    ) as client:
        registered = (await client.post("/api/v1/auth/register", json={
            "username": "MySQL", "email": "mysql@example.com", "password": "password123",
        })).json()["data"]
        headers = {"Authorization": "Bearer " + registered["token"]}
        conv_id = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        upload = (await client.post("/api/v1/attachments", headers=headers,
                                   data={"conversation_id": conv_id, "sha256": hashlib.sha256(data).hexdigest()},
                                   files={"file": ("red.png", data, "image/png")})).json()["data"]
        request = {"action": "send", "content": [{"type": "image", "attachment_id": upload["id"]}]}
        accepted = await client.post(f"/api/v1/conversations/{conv_id}/runs", headers=headers, json=request)
        assert accepted.status_code == 202
        run_id = accepted.json()["data"]["id"]
        stream = await client.get(f"/api/v1/runs/{run_id}/events", headers=headers)
        progress = [
            data for name, data in parse_sse(stream.text)
            if name == "progress" and data.get("call_id") == "review-1"
        ]
        assert [data["state"] for data in progress] == ["running", "completed"]
        conversations = (await client.get("/api/v1/conversations?limit=1", headers=headers)).json()["data"]
        assert [(row["id"], row["active_run"]) for row in conversations] == [(conv_id, None)]
        history = (await client.get(f"/api/v1/conversations/{conv_id}/messages", headers=headers)).json()["data"]
        assert len(history) == 2 and history[0]["content"][0]["attachment"]["id"] == upload["id"]
        archived = history[1]["events"]
        assert [event["name"] for event in archived] == ["progress", "message"]
        assert archived[0]["data"]["call_id"] == "review-1"
        assert archived[0]["data"]["state"] == "completed"
        assert archived[1]["data"]["text"] == "看到了图片"
        first_answer = history[1]["id"]
        retry = await client.post(f"/api/v1/conversations/{conv_id}/runs", headers=headers,
                                  json={"action": "regenerate"})
        await client.get(f"/api/v1/runs/{retry.json()['data']['id']}/events", headers=headers)

    async with AsyncSession(mysql_engine, expire_on_commit=False) as session:
        conv = await session.get(Conversation, conv_id)
        rows = (await session.exec(select(Message).where(Message.conversation_id == conv_id))).all()
        runs = (await session.exec(select(AgentRun).where(AgentRun.conversation_id == conv_id))).all()
        attachment = await session.get(Attachment, upload["id"])
        assert len(rows) == 2 and all(row.id != first_answer for row in rows)
        assert (await session.get(AgentRun, run_id)).assistant_message_id is None
        serialized = json.dumps([conv.model_dump(mode="json"), *[row.model_dump(mode="json") for row in rows],
                                 *[run.model_dump(mode="json") for run in runs]], ensure_ascii=False)
        assert "base64" not in serialized and "attachments/" in serialized
        assert attachment.stored.startswith("attachments/") and not Path(attachment.stored).is_absolute()
        saved_context = conv.context_messages
        user = next(row for row in rows if row.role == "user")
    # 模拟最终提交前数据库异常，答案、快照和运行状态不能部分更新。
    from app.agent.harness.context.messages import build_snapshot
    service = RunService(agent=agent)
    outcome = RunOutcome(
        status="completed",
        final_message=AIMessage(content="不能被保存"),
        snapshot=await build_snapshot([]),
    )
    with pytest.raises(RuntimeError, match="rollback"):
        async with db.session_scope() as session:
            await service.save_run_result(
                session,
                user_id=conv.user_id,
                conversation_id=conv_id,
                user_message_id=user.id,
                action="regenerate",
                outcome=outcome,
            )
            raise RuntimeError("rollback")
    async with AsyncSession(mysql_engine) as session:
        assert (await session.get(Conversation, conv_id)).context_messages == saved_context
        answers = (await session.exec(select(Message).where(Message.role == "assistant"))).all()
        assert len(answers) == 1 and answers[0].content[0]["text"] == "看到了图片"
    async with mysql_engine.connect() as connection:
        attachment_columns = await connection.run_sync(
            lambda conn: [column["name"] for column in inspect(conn).get_columns("attachments")]
        )
        assert "text" not in attachment_columns and "user_id" not in attachment_columns
        run_columns = await connection.run_sync(
            lambda conn: [column["name"] for column in inspect(conn).get_columns("agent_runs")]
        )
        message_columns = await connection.run_sync(
            lambda conn: [column["name"] for column in inspect(conn).get_columns("messages")]
        )
        assert "usage" not in run_columns and "tokens" not in message_columns
        assert set(run_columns) == {column.name for column in AgentRun.__table__.columns}
        assert set(message_columns) == {column.name for column in Message.__table__.columns}

async def test_mysql_schema_has_no_usage_columns_and_matches_orm(
    mysql_engine: AsyncEngine,
) -> None:
    """新库 create_all 后 agent_runs 无 usage、messages 无 tokens，ORM 与实际列一致。"""
    async with mysql_engine.connect() as connection:
        def columns(conn: Any, table: str) -> set[str]:
            """读取指定表的 information_schema 列名集合。"""
            return {column["name"] for column in inspect(conn).get_columns(table)}

        run_columns = await connection.run_sync(columns, "agent_runs")
        message_columns = await connection.run_sync(columns, "messages")
    assert "usage" not in run_columns
    assert "tokens" not in message_columns
    assert run_columns == {column.name for column in AgentRun.__table__.columns}
    assert message_columns == {column.name for column in Message.__table__.columns}
