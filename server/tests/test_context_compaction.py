"""有效上下文捕获、原生序列化、严格恢复及新表初始化。"""

from __future__ import annotations

from dataclasses import replace
import hashlib
from pathlib import Path
from typing import Any
from io import BytesIO
from unittest.mock import Mock

import pytest
from tests.conftest import workspace_backend
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    ToolMessage,
    message_to_dict,
)
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlmodel import SQLModel
from sqlmodel.ext.asyncio.session import AsyncSession

from app.repositories import chat as repo
from app.agent.runtime.contracts import AgentRunContext
from app.agent.roles.tutor import build_tutor_agent
from app.agent.harness.context.messages import (
    dump_messages,
    load_messages,
    project_reasoning,
    snapshot_messages,
    validate_messages,
)
from app.agent.harness.context.tokens import count_context_tokens
from app.agent.runtime.contracts import ChatPrincipal, RunCheckpoint, RunOutcome
from app.agent.runtime.stream import stream_graph
from app.agent.runtime.backend import build_backend
from app.core.config import settings
from app.core.database import init_db
from app.models import Conversation


class BoundModel(FakeMessagesListChatModel):
    """允许生产图绑定工具的离线响应模型。"""

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        """复用既定响应，不连接外部服务。"""
        return self


@pytest.mark.parametrize(
    "broken",
    [
        [{"type": "not-a-message", "data": {}}],
        [{"type": "tool", "data": {"content": "孤立结果", "tool_call_id": "missing"}}],
        [
            {
                "type": "ai",
                "data": {"content": "", "tool_calls": [{"id": "a", "name": "x", "args": {}}]},
            }
        ],
        [{"type": "human", "data": {}}],
        [{"type": "ai", "data": {"content": "", "invalid_tool_calls": [
            {"id": "broken", "name": "write_file", "args": '{"content":', "error": "invalid JSON"},
        ]}}],
    ],
)
def test_corrupt_native_context_is_rejected(broken: list[dict]) -> None:
    """损坏原生消息必须报错，不恢复空历史或伪造普通正文。"""
    with pytest.raises((ValueError, TypeError)):
        load_messages(broken)


def test_native_roundtrip_preserves_tool_protocol_and_strips_reasoning() -> None:
    """保留完整调用、ID 和元数据；思考仅流式展示不持久化。"""
    original = [
        HumanMessage(content="问题", id="user"),
        AIMessage(
            content="正文",
            id="ai",
            additional_kwargs={"reasoning_content": "秘密思考"},
            tool_calls=[{"id": "c", "name": "read_file", "args": {"file_path": "/x"}}],
        ),
        ToolMessage(
            content="结果",
            tool_call_id="c",
            name="read_file",
            status="error",
            artifact={"exit_code": 2},
        ),
    ]
    restored = load_messages(dump_messages(snapshot_messages(original)))
    assert restored[1].id == "ai" and restored[1].tool_calls == original[1].tool_calls
    assert "reasoning_content" not in restored[1].additional_kwargs
    assert restored[2].artifact == {"exit_code": 2} and restored[2].status == "error"
    assert original[1].additional_kwargs["reasoning_content"] == "秘密思考"


@pytest.mark.parametrize("structured", [False, True])
def test_history_cleanup_precedes_snapshot_serialization(structured: bool) -> None:
    """历史清理覆盖全部思考块，不改原对象、非助手消息或工具协议元数据。"""
    content = [
        "正文前缀",
        {"type": "text", "text": "正文内容"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}},
        *[
            {"type": kind, "text": "不持久化的思考"}
            for kind in ("thinking", "reasoning", "reasoning_content", "redacted_thinking")
        ],
    ]
    original = [
        HumanMessage(content="问题", additional_kwargs={"reasoning": "用户数据"}),
        AIMessage(
            content=content if structured else "正文",
            id="native-ai",
            additional_kwargs={
                "reasoning": "思考",
                "reasoning_content": "供应商思考",
                "metadata": {"agent": "tutor"},
            },
            response_metadata={"model": "offline"},
            usage_metadata={"input_tokens": 10, "output_tokens": 2, "total_tokens": 12},
            tool_calls=[{"id": "call", "name": "read_file", "args": {"file_path": "/a.md"}}],
        ),
        ToolMessage(
            content="结果",
            tool_call_id="call",
            status="error",
            artifact={"exit_code": 2},
            additional_kwargs={"reasoning": "工具数据"},
        ),
    ]
    before = [message_to_dict(message) for message in original]
    saved = dump_messages(snapshot_messages(original))
    expected = [message_to_dict(message) for message in original]
    expected_ai = expected[1]["data"]
    expected_ai["additional_kwargs"] = {"metadata": {"agent": "tutor"}}
    if structured:
        expected_ai["content"] = content[:3]
    assert saved == expected
    assert [message_to_dict(message) for message in original] == before
    validate_messages(load_messages(saved))
    saved[1]["data"]["additional_kwargs"]["metadata"]["agent"] = "changed"
    assert original[1].additional_kwargs["metadata"]["agent"] == "tutor"


async def test_official_summary_snapshot_roundtrips_across_runs(
    tmp_path: Path,
) -> None:
    """多次运行恢复官方摘要事件投影后的快照，不按消息数量猜测摘要覆盖范围。"""
    principal = ChatPrincipal("u", "c", tmp_path / "ws", tmp_path / "memory")
    (tmp_path / "skills").mkdir()
    backend = build_backend(principal, skills_dir=tmp_path / 'skills', shell_timeout=2, role='tutor')
    (principal.memory_dir / "AGENTS.md").write_text("学习者")
    # 固定 Prompt 与工具 Schema 约占 1.1 万 Token，预算必须明显高于它才能压缩历史。
    cfg = replace(
        settings,
        skills_dir=tmp_path / "skills",
        agent=replace(
            settings.agent,
            context=replace(settings.agent.context, context_window=32768),
            llm=replace(settings.agent.llm, max_output_tokens=8192),
        ),
    )
    history = [HumanMessage(content="最初约束")]
    for i in range(4):
        history.extend(
            [
                AIMessage(
                    content="",
                    tool_calls=[{"id": f"c{i}", "name": "write_file", "args": {
                        "file_path": str(principal.workspace_dir / f"lesson{i}.md"),
                        "content": "完整写入正文" * 900,
                    }}],
                ),
                ToolMessage(content="写入成功，size_bytes: 16200", tool_call_id=f"c{i}", name="write_file"),
            ]
        )
    history.append(HumanMessage(content="当前问题"))
    for iteration in range(2):
        outcome: RunOutcome | None = None
        model = BoundModel(
            responses=[
                *([AIMessage(content="保留最初约束的摘要")] if iteration == 0 else []),
                AIMessage(
                    content="完整最终答案",
                    id=f"final-{iteration}",
                    response_metadata={"native": True},
                )
            ]
        )
        run_ctx = AgentRunContext(principal=principal, cfg=cfg)
        graph = build_tutor_agent(model, run_ctx)
        async for item in stream_graph(graph, history, principal=principal, cfg=cfg):
            if isinstance(item, RunOutcome):
                outcome = item
        assert outcome is not None and outcome.snapshot is not None
        assert outcome.snapshot.messages[0].additional_kwargs.get("lc_source") == "summarization"
        assert len(outcome.snapshot.messages) <= len(history) + 1
        assert outcome.final_message is not None and outcome.final_message.id == f"final-{iteration}"
        snapshot = load_messages(dump_messages(snapshot_messages(outcome.snapshot.messages)))
        validate_messages(snapshot)
        history = [*snapshot, HumanMessage(content="更多上下文" * 200)]
    assert list((principal.workspace_dir / "conversation_history").rglob("*"))
    assert not (principal.workspace_dir / "workspace").exists()


async def test_compaction_budget_failure_closes_engine_progress(tmp_path: Path) -> None:
    """摘要生成后仍超预算时引擎直接报告压缩失败，保留原断点且不调用主模型。"""
    from langchain.agents import create_agent

    from app.agent.harness.middleware.summary import build_summary_middleware
    from app.agent.runtime.contracts import StreamEvent

    cfg = replace(settings, agent=replace(
        settings.agent,
        context=replace(settings.agent.context, context_window=4096),
        llm=replace(settings.agent.llm, max_output_tokens=256),
    ))
    principal = ChatPrincipal("u", "c", tmp_path, tmp_path / "memory")
    model = BoundModel(responses=[AIMessage(content="超出预算的摘要" * 4000)])
    history = [
        HumanMessage(id="old-user", content="历史约束" * 2500),
        AIMessage(id="old-answer", content="已确认"),
        HumanMessage(id="current-user", content="继续完成任务"),
    ]
    graph = create_agent(model, middleware=[build_summary_middleware(
        model, name="tutor", backend=workspace_backend(tmp_path), cfg=cfg,
    )])

    items = [item async for item in stream_graph(graph, history, principal=principal, cfg=cfg)]
    outcome = items[-1]
    assert isinstance(outcome, RunOutcome) and outcome.status == "failed"
    progress = [item.data for item in items if isinstance(item, StreamEvent)
                and item.name == "progress" and item.data["phase"] == "summary"]
    assert [event["state"] for event in progress] == ["running", "failed"]
    assert "summary" not in progress[-1]
    assert outcome.snapshot is not None
    assert [message.content for message in outcome.snapshot.messages] == [message.content for message in history]
    assert not any(isinstance(item, StreamEvent) and item.name == "message" for item in items)
    assert any("上下文压缩未完成" in note for note in outcome.exception.__notes__)


async def test_compaction_commits_once_during_provider_overflow_recovery(tmp_path: Path) -> None:
    """压缩完成后主模型溢出只缩减文档再请求，不重复提交摘要或覆盖已完成状态。"""
    from langchain.agents import create_agent
    from langchain_core.exceptions import ContextOverflowError
    from langchain_core.outputs import ChatResult

    from app.agent.harness.context.images import CONTENT_FULL, CONTENT_REFERENCE
    from app.agent.harness.middleware.summary import build_summary_middleware
    from app.agent.runtime.contracts import StreamEvent

    class OverflowOnceModel(BoundModel):
        """在摘要之后的首个主模型请求上模拟供应商判定溢出。"""

        calls: int = 0

        def _generate(
            self, messages: list[BaseMessage], stop: list[str] | None = None,
            run_manager: Any = None, **kwargs: Any,
        ) -> ChatResult:
            """第一次生成摘要、第二次报溢出、第三次返回主回答。"""
            self.calls += 1
            if self.calls == 2:
                raise ContextOverflowError("context length exceeded")
            return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)

    cfg = replace(settings, agent=replace(
        settings.agent,
        context=replace(settings.agent.context, context_window=4096),
        llm=replace(settings.agent.llm, max_output_tokens=256),
    ))
    principal = ChatPrincipal("u", "c", tmp_path, tmp_path / "memory")
    model = OverflowOnceModel(responses=[AIMessage(content="任务摘要"), AIMessage(content="任务完成")])
    history = [
        HumanMessage(content="历史约束" * 2500),
        AIMessage(content="已确认"),
        HumanMessage(id="current-user", content=[
            {"type": "text", "text": "继续分析文档"},
            {"type": "text", "text": "完整文档摘录" * 80, "extras": {
                "attachment_id": "doc-1", "filename": "notes.md", "kind": "text",
                "stored": "attachments/doc-1.md", "extracted_path": "attachments/doc-1.extracted.md",
                "content_state": CONTENT_FULL,
            }},
        ]),
    ]
    graph = create_agent(model, middleware=[build_summary_middleware(
        model, name="tutor", backend=workspace_backend(tmp_path), cfg=cfg,
    )])
    items = [item async for item in stream_graph(graph, history, principal=principal, cfg=cfg)]
    outcome = items[-1]
    assert isinstance(outcome, RunOutcome) and outcome.status == "completed"
    assert model.calls == 3 and outcome.final_message.content == "任务完成"
    progress = [item.data for item in items if isinstance(item, StreamEvent)
                and item.name == "progress" and item.data["phase"] == "summary"]
    assert [event["state"] for event in progress] == ["running", "completed"]
    assert progress[-1]["summary"] == "任务摘要"
    current_user = next(message for message in outcome.snapshot.messages if message.id == "current-user")
    assert current_user.content[1]["extras"]["content_state"] == CONTENT_REFERENCE


async def test_large_tool_result_is_saved_at_real_workspace_path(tmp_path: Path) -> None:
    """生产图将长工具结果落盘到真实会话目录，并向模型返回相同可读路径。"""
    from langchain_core.tools import tool

    payload = "完整工具输出 password=fake-only\n" + "x" * 90000

    @tool
    def long_output() -> str:
        """返回超过框架归档阈值的虚构工具输出。"""
        return payload

    skills = tmp_path / "skills"
    skills.mkdir()
    principal = ChatPrincipal("u", "c", tmp_path / "workspace/chat/u/c", tmp_path / "memory")
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2, role='tutor')
    model = BoundModel(
        responses=[
            AIMessage(content="", tool_calls=[{"id": "delegate", "name": "task", "args": {
                "subagent_type": "worker", "description": "读取大型工具输出",
            }}]),
            AIMessage(content="", tool_calls=[{"id": "long", "name": "long_output", "args": {}}]),
            AIMessage(content="子任务完成"),
            AIMessage(content="完成"),
        ]
    )
    outcome: RunOutcome | None = None
    cfg = replace(settings, skills_dir=skills)
    run_ctx = AgentRunContext(principal=principal, cfg=cfg)
    graph = build_tutor_agent(model, replace(run_ctx, mcp_tools=tuple([long_output])))
    async for item in stream_graph(graph, [HumanMessage(content="读取工具结果")], principal=principal, cfg=cfg):
        if isinstance(item, RunOutcome):
            outcome = item
    files = list((principal.workspace_dir / "large_tool_results").rglob("*"))
    saved = next(file for file in files if file.is_file())
    assert saved.read_text() == payload
    assert outcome is not None and outcome.final_message.content == "完成"
    assert backend.download_files(["/" + saved.relative_to(principal.workspace_dir).as_posix()])[0].content.decode() == payload
    assert not (principal.workspace_dir / "workspace").exists()


async def test_checkpoint_contains_the_just_completed_tool_batch(tmp_path: Path) -> None:
    """检查点包含刚归并的完整工具批次，不能在工具终态事件时保存旧快照。"""
    skills = tmp_path / "skills"
    skills.mkdir()
    cfg = replace(settings, skills_dir=skills)
    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    outcome: RunOutcome | None = None
    model = BoundModel(responses=[
        AIMessage(content="", tool_calls=[
            {"id": name, "name": "write_file", "args": {
                "file_path": f"/{name}.txt", "content": name,
            }}
            for name in ("first", "second")
        ]),
        AIMessage(content="完成"),
    ])
    graph = build_tutor_agent(model, AgentRunContext(principal, cfg))
    checkpoints = []
    async for item in stream_graph(
        graph, [HumanMessage(content="并行写两个文件")], principal=principal, cfg=cfg,
    ):
        if isinstance(item, RunCheckpoint):
            checkpoints.append(load_messages(dump_messages(item.snapshot.messages)))
        elif isinstance(item, RunOutcome):
            outcome = item

    assert checkpoints
    for snapshot in checkpoints:
        assert isinstance(snapshot[-1], ToolMessage)
        assert {m.tool_call_id for m in snapshot if isinstance(m, ToolMessage)} == {"first", "second"}
    assert outcome is not None and outcome.final_message.content == "完成"
    assert (principal.workspace_dir / "first.txt").read_text() == "first"
    assert (principal.workspace_dir / "second.txt").read_text() == "second"


async def test_http_multimodal_summary_is_restored_from_database(
    test_engine: AsyncEngine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实 HTTP 三轮验证原图按需发送、摘要落库恢复和展示历史独立保存。"""
    from PIL import Image

    from app.agent.roles import tutor
    from tests.conftest import make_test_client, run_to_end
    from tests.test_chat_api_sse import login, parse_sse

    captured: list[list[BaseMessage]] = []

    class CapturingModel(BoundModel):
        """只替换远端模型，消息构建、摘要与数据库均使用生产链路。"""

        def _generate(
            self, messages: list[BaseMessage], stop: Any = None,
            run_manager: Any = None, **kwargs: Any,
        ) -> Any:
            """记录实际模型输入并返回固定的主回答或摘要。"""
            captured.append(list(messages))
            return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)

    model = CapturingModel(responses=[
        AIMessage(content="已确认的图片背景" * 1800),
        AIMessage(content="已分析图片；保留用户任务和附件。"),
        AIMessage(content="第二轮完成"),
        AIMessage(content="第三轮完成"),
    ])

    def build_model(cfg: Any) -> CapturingModel:
        """替换客户端创建入口，禁止真实供应商外呼。"""
        return model

    monkeypatch.setattr(tutor, "build_chat_model", build_model)
    skills = tmp_path / "skills"
    skills.mkdir()
    cfg = replace(settings, skills_dir=skills, agent=replace(
        settings.agent,
        llm=replace(settings.agent.llm, max_output_tokens=8192, image_inputs=True),
        context=replace(settings.agent.context, context_window=32768),
    ))
    image = BytesIO()
    Image.new("RGB", (4, 4), "white").save(image, format="PNG")
    data = image.getvalue()
    async with make_test_client(
        agent=tutor.TutorAgent(cfg=cfg), workspace_root=tmp_path / "chat",
        memory_root=tmp_path / "memory",
    ) as client:
        headers = await login(client)
        conversation_id = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]
        uploaded = await client.post(
            "/api/v1/attachments", headers=headers,
            data={"conversation_id": conversation_id, "sha256": hashlib.sha256(data).hexdigest()},
            files={"file": ("chart.png", data, "image/png")},
        )
        assert uploaded.status_code == 200
        attachment_id = uploaded.json()["data"]["id"]
        url = f"/api/v1/conversations/{conversation_id}/runs"
        for question, ids in (("分析图片", [attachment_id]), ("继续", []), ("再继续", [])):
            response = await run_to_end(
                client, url, headers=headers,
                json={'action': 'send', 'content': [{'type': 'text', 'text': question}] + [{ 'type': 'image', 'attachment_id': aid} for aid in ids]},
            )
            assert response.status_code == 200
            assert any(name == "done" and event["status"] == "completed"
                       for name, event in parse_sse(response.text))
        history = (await client.get(url.removesuffix("/runs") + "/messages", headers=headers)).json()["data"]

    assert len(history) == 6 and history[-1]["content"] == [{"type": "text", "text": "第三轮完成"}]
    assert len(captured) == 4
    assert any(block.get("type") == "image" and block.get("base64") for block in captured[0][-1].content)
    assert "data:image/png;base64," not in str(captured[1:])
    assert any(message.additional_kwargs.get("lc_source") == "summarization" for message in captured[-1])
    async with AsyncSession(test_engine) as session:
        conversation = await session.get(Conversation, conversation_id)
        snapshot = load_messages(conversation.context_messages)
        assert snapshot[0].additional_kwargs.get("lc_source") == "summarization"
        assert "data:image/png;base64," not in str(conversation.context_messages)
        assert len(snapshot) < len(history)


async def test_init_db_creates_snapshot_tables_and_preserves_existing_rows(
    test_engine: AsyncEngine,
) -> None:
    """开发库从空表初始化后可保存快照，重复启动不会清空已有会话。"""
    async with test_engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.drop_all)
    await init_db()
    async with AsyncSession(test_engine, expire_on_commit=False) as session:
        conv = await repo.create_conversation(session, "u", "新会话")
        assert conv.context_messages == []
        question = await repo.save_user_turn(session, conv, content=[{"type": "text", "text": "问题"}])
        conv.context_messages = dump_messages([HumanMessage(content="问题")])
        await session.commit()
        conversation_id, question_id = conv.id, question.id
    await init_db()
    async with AsyncSession(test_engine) as session:
        conv = await session.get(Conversation, conversation_id)
        assert load_messages(conv.context_messages)[0].content == "问题"
        question = await repo.get_last_user_message(session, conversation_id)
        assert question.id == question_id and conv.input_context == []


def test_pinned_framework_private_hooks_exist() -> None:
    """锁定摘要、上下文编辑与子代理隔离依赖的私有接口；升级框架必须先过此测试。"""
    from deepagents.middleware._state import private_state_field_names
    from deepagents.middleware.summarization import SummarizationMiddleware
    from langchain.agents.middleware import ContextEditingMiddleware

    assert callable(SummarizationMiddleware._apply_event_to_messages)
    assert hasattr(SummarizationMiddleware, "_input_budget")
    assert hasattr(ContextEditingMiddleware, "awrap_model_call")
    assert callable(private_state_field_names)


def test_project_reasoning_falls_back_after_summarization() -> None:
    """仅剩摘要触发的 HumanMessage 时仍保留当前轮同源工具思考。"""
    summary = HumanMessage(content="摘要内容", additional_kwargs={"lc_source": "summarization"})
    ai_tool = AIMessage(
        content="",
        tool_calls=[{"id": "c1", "name": "read_file", "args": {"file_path": "a.txt"}}],
        additional_kwargs={"reasoning_content": "先检查文件内容"},
        response_metadata={"model_source": "src-1"},
    )
    projected = project_reasoning([summary, ai_tool], "src-1")
    assert projected[1].additional_kwargs.get("reasoning_content") == "先检查文件内容"


def test_token_counter_ignores_inline_base64_text() -> None:
    """Base64 图片载荷按固定视觉常量估算，不作为普通文本计算巨量 Token。"""
    huge_data_url = "data:image/png;base64," + "A" * 200_000
    msg = HumanMessage(content=[
        {"type": "text", "text": "分析图片"},
        {"type": "image_url", "image_url": {"url": huge_data_url}},
    ])
    tokens = count_context_tokens([msg])
    assert tokens < 2000


async def test_tool_history_edit_changes_request_only_and_keeps_protocol() -> None:
    """旧工具清理只替换请求正文和长参数，不删除配对、不修改原始历史。"""
    from langchain.agents.middleware.types import ModelRequest, ModelResponse

    from app.agent.harness.middleware.context import ToolHistoryMiddleware

    history: list[BaseMessage] = [HumanMessage(content="用户目标")]
    for index in range(5):
        history.extend([
            AIMessage(content="", tool_calls=[{
                "id": f"read-{index}", "name": "read_file",
                "args": {"file_path": f"/{index}.md", "query": "完整参数" * 300},
            }]),
            ToolMessage(
                content="完整工具正文" * 500, tool_call_id=f"read-{index}", name="read_file",
                status="error" if index == 0 else "success", artifact={"details": "原始附件"},
            ),
        ])
    count_context_tokens(history)
    before = dump_messages(history)
    captured: list[BaseMessage] = []

    async def handle(request: ModelRequest) -> ModelResponse:
        """记录传给模型的请求副本。"""
        captured.extend(request.messages)
        return ModelResponse(result=[AIMessage(content="完成")])

    middleware = ToolHistoryMiddleware(trigger=1, keep=1)
    await middleware.awrap_model_call(
        ModelRequest(model=BoundModel(responses=[]), messages=history, state={"messages": history}, runtime=None),
        handle,
    )
    validate_messages(captured)
    assert len(captured) == len(history)
    assert captured[2].content == "[cleared]" and captured[2].artifact is None
    assert captured[2].status == "error" and captured[2].tool_call_id == "read-0"
    assert captured[1].tool_calls[0]["args"]["file_path"] == "/0.md"
    assert len(captured[1].tool_calls[0]["args"]["query"]) <= 301
    assert captured[-1].content == history[-1].content
    assert dump_messages(history) == before


async def test_summary_preserves_attachment_index_without_base64_or_vision_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """历史压缩仅裁剪运行时上下文，保留图片真实元数据与分析结论，不传 Base64 也不调视觉模型。"""
    skills = tmp_path / "skills"
    skills.mkdir()
    principal = ChatPrincipal("u", "c", tmp_path / "ws", tmp_path / "memory")
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2, role='tutor')
    img_path = principal.workspace_dir / "attachments" / "math.png"
    img_path.parent.mkdir(parents=True, exist_ok=True)
    img_bytes = b"\x89PNG\r\n\x1a\n" + b"\x01" * 64
    img_path.write_bytes(img_bytes)

    vision_spy = Mock(side_effect=AssertionError("生成摘要禁止调用视觉模型"))
    monkeypatch.setattr("app.agent.tools.vision.get_vision_client", vision_spy)

    captured_prompts: list[str] = []

    class _SummarySpyModel(BoundModel):
        def _generate(self, messages: Any, stop: Any = None, run_manager: Any = None, **kwargs: Any) -> Any:
            captured_prompts.append(str(messages[-1].content))
            return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)

    cfg = replace(
        settings,
        skills_dir=skills,
        agent=replace(
            settings.agent,
            context=replace(settings.agent.context, context_window=32768),
            llm=replace(settings.agent.llm, max_output_tokens=8192),
        ),
    )
    model = _SummarySpyModel(responses=[
        AIMessage(content="## 当前目标\n求解函数极值。\n## 文件附件\n已知分析：待补充。"),
        AIMessage(content="最终回复"),
    ])
    ref = {
        "attachment_id": "img_001",
        "filename": "question.png",
        "stored": "attachments/math.png",
        "mime": "image/png",
        "kind": "image",
        "sha256": hashlib.sha256(img_bytes).hexdigest(),
    }
    history = [
        HumanMessage(
            content=[
                {"type": "text", "text": "分析这道数学题"},
                {"type": "image", "url": "/attachments/math.png", "mime_type": "image/png", "extras": ref},
            ],
        ),
        AIMessage(content="", tool_calls=[{"id": "v1", "name": "review", "args": {"image_url": "attachments/math.png", "prompt": "识别题目"}}]),
        ToolMessage(content="这是一道函数求导与极值计算题。", name="review", tool_call_id="v1"),
        AIMessage(content="步骤一完成" + "填充内容" * 3000),
        HumanMessage(content="重新讲解第一张图中的题目"),
    ]
    outcome: RunOutcome | None = None
    run_ctx = AgentRunContext(principal=principal, cfg=cfg)
    graph = build_tutor_agent(model, run_ctx)
    async for item in stream_graph(graph, snapshot_messages(history), principal=principal, cfg=cfg):
        if isinstance(item, RunOutcome):
            outcome = item

    assert len(captured_prompts) == 2
    assert "A" * 100 not in captured_prompts[0]
    assert "attachments/math.png" in captured_prompts[0]
    assert "这是一道函数求导与极值计算题。" in captured_prompts[0]
    assert outcome is not None and outcome.snapshot is not None
    assert outcome.snapshot.messages[0].additional_kwargs.get("lc_source") == "summarization"
    assert img_path.read_bytes() == img_bytes
    vision_spy.assert_not_called()


