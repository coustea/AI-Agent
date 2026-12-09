"""统一附件预处理测试：图片引用、多轮恢复与文档规划检索。"""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from tests.conftest import workspace_backend
from langchain_core.tools import BaseTool
from langchain_core.exceptions import ModelTimeoutError
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import ToolException
from PIL import Image
from sqlmodel.ext.asyncio.session import AsyncSession

from app.repositories import chat as repo
from app.storage import documents
from app.services import inputs as pipeline_mod
from app.agent.harness.context import images as image_mod
from app.storage import files as att_mod
from app.agent.harness.context.messages import dump_messages
from app.services import attachments as attachments_service
from app.agent.runtime.contracts import ChatPrincipal
from app.core.config import settings
from app.models import Attachment


def _make_png_bytes(color: tuple[int, int, int] = (30, 120, 200)) -> bytes:
    """生成最小合法 PNG 图片字节用于测试。"""
    buf = BytesIO()
    img = Image.new("RGB", (64, 32), color=color)
    img.save(buf, format="PNG")
    return buf.getvalue()


async def test_native_message_keeps_original_text_and_image_paths(
    db_session: AsyncSession, temp_roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """上传即提取文档，本轮消息保留原始文字和图片引用，数据库不存二进制。"""
    ws, mem = temp_roots
    cfg = replace(settings, chat_workspace_dir=ws, memory_dir=mem)
    conv = await repo.create_conversation(db_session, "u")
    doc = await attachments_service.upload_attachment(
        db_session, user_id="u", conversation_id=conv.id, filename="notes.md",
        data=b"# notes\nmutex condition", sha256=hashlib.sha256(b"# notes\nmutex condition").hexdigest(),
        cfg=cfg,
    )
    raw = _make_png_bytes()
    image = await attachments_service.upload_attachment(
        db_session, user_id="u", conversation_id=conv.id, filename="chart.png",
        data=raw, sha256=hashlib.sha256(raw).hexdigest(),
        cfg=cfg,
    )
    rows = [await db_session.get(Attachment, item.id) for item in (image, doc)]
    assert doc.text_length and not image.text_length
    assert rows[0].stored.startswith("attachments/")
    assert rows[1].extracted_path.endswith(".extracted.md")
    before = set((ws / "u" / conv.id).rglob("*"))
    loader = Mock(side_effect=AssertionError("构建消息不调用模型或重新提取文档"))
    monkeypatch.setattr(att_mod, "extract_document_text", loader)
    monkeypatch.setattr("app.agent.tools.vision.get_vision_client", loader)
    message = await pipeline_mod.build_user_message(
        [{"type": "text", "text": "<user>原始问题</user>"},
         {"type": "image", "attachment_id": image.id}, {"type": "file", "attachment_id": doc.id}],
        attachments={row.id: row for row in rows}, workspace_dir=ws / "u" / conv.id, text_budget=4000,
    )
    assert message.content[0] == {"type": "text", "text": "<user>原始问题</user>"}
    assert message.content[1]["type"] == "image" and message.content[1]["url"] == "/" + rows[0].stored
    assert "mutex condition" in message.content[2]["text"]
    assert "base64" not in json.dumps(dump_messages([message]))
    assert "text" not in rows[0].model_dump()
    assert set((ws / "u" / conv.id).rglob("*")) == before
    loader.assert_not_called()


@pytest.mark.parametrize("budget", [0, 170, 250, 400, 2000])
def test_document_selection_ranks_question_and_preserves_source_order(budget: int) -> None:
    """BM25 优先匹配问题且按原文顺序返回，不额外调用规划模型。"""
    chunks = [
        documents.DocumentChunk(1, "主题", "a" * 80),
        documents.DocumentChunk(2, "主题", "banker target " * 10),
        documents.DocumentChunk(3, "主题", "filler" * 100),
        documents.DocumentChunk(4, "主题", "alpha" * 5),
    ]
    selected = documents.select_chunks(chunks, "banker", budget)
    assert selected and any(chunk.chunk_id == 2 for chunk in selected)
    assert [chunk.chunk_id for chunk in selected] == sorted(chunk.chunk_id for chunk in selected)
    assert len(selected) == 1 or sum(len(chunk.body) + 32 for chunk in selected) <= budget
    assert documents.select_chunks([], "banker", budget) == []


async def test_vision_error_keeps_actual_client_configuration(
    review: BaseTool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """视觉调用错误携带客户端读取的全局模型名称及请求时限。"""
    from dataclasses import replace

    from app.core.config import settings
    from app.core.logger import error_reason

    class FailedVision:
        """替代真实网络客户端。"""

        async def ainvoke(self, messages: Any, config: dict[str, Any]) -> Any:
            """模拟上游请求超时。"""
            raise ModelTimeoutError("视觉响应读取超时")

    vision_cfg = replace(settings.agent.vision, model="isolated-vision", timeout=0.3)
    monkeypatch.setattr("app.agent.tools.vision.settings", replace(
        settings, agent=replace(settings.agent, vision=vision_cfg),
    ))
    monkeypatch.setattr("app.agent.tools.vision.get_vision_client", Mock(
        return_value=(FailedVision(), asyncio.Semaphore(3)),
    ))
    with pytest.raises(ToolException) as raised:
        await review.ainvoke({"image_url": "https://example.test/image.png", "prompt": "分析图片"})
    assert isinstance(raised.value.__cause__, ModelTimeoutError)
    reason = error_reason(raised.value.__cause__)
    assert "视觉模型暂时不可用" in str(raised.value)
    assert "视觉响应读取超时" in reason


@pytest.mark.parametrize("source", ["relative", "absolute", "url", "data"])
async def test_review_accepts_local_files_and_image_urls(
    review: BaseTool,
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str,
) -> None:
    """图片工具接受工作区路径和远程地址，拒绝把内联图片写入工具参数。"""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app.agent.harness.context.images import TURN_ATTACHMENT_STATE, TurnAttachmentState

    image = tmp_path / "image.png"
    image.write_bytes(_make_png_bytes())
    mime, payload = image_mod.encode_image(image)
    encoded = f"data:{mime};base64,{payload}"
    inputs = {
        "relative": "image.png", "absolute": "/image.png",
        "url": "https://example.com/image.png", "data": encoded,
    }
    invoke = AsyncMock(return_value=AIMessage(content="图片内容"))
    monkeypatch.setattr("app.agent.tools.vision.get_vision_client", Mock(
        return_value=(SimpleNamespace(ainvoke=invoke), asyncio.Semaphore(3)),
    ))
    state = TurnAttachmentState()
    token = TURN_ATTACHMENT_STATE.set(state)
    try:
        if source == "data":
            with pytest.raises(ToolException, match="原件路径"):
                await review.ainvoke({"image_url": encoded, "prompt": "描述图片"})
            invoke.assert_not_called()
            return
        assert await review.ainvoke({"image_url": inputs[source], "prompt": "描述图片"}) == "图片内容"
        content = invoke.call_args.args[0][0].content
        assert content[0] == {"type": "text", "text": "描述图片"}
        assert content[1]["image_url"]["url"] == (inputs[source] if source == "url" else encoded)
    finally:
        TURN_ATTACHMENT_STATE.reset(token)


async def test_turn_image_cache_reuses_encoding_for_each_review(
    review: BaseTool,
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同一轮任务内复用原图编码，每次 review 均调用模型，改图后重新编码。"""
    from app.agent.harness.context import images as att_storage
    from app.agent.harness.context.images import (
        TURN_ATTACHMENT_STATE,
        TurnAttachmentState,
        encode_model_messages,
    )

    ws = tmp_path
    img = ws / "slide.png"
    raw = _make_png_bytes()
    img.write_bytes(raw)
    sha = hashlib.sha256(raw).hexdigest()

    encode_calls = 0
    orig_b64 = att_storage.base64.b64encode

    def spy_b64(data: bytes) -> bytes:
        nonlocal encode_calls
        encode_calls += 1
        return orig_b64(data)

    monkeypatch.setattr(att_storage.base64, "b64encode", spy_b64)

    class _FakeModel:
        def __init__(self) -> None:
            self.calls = 0

        async def ainvoke(self, messages: Any, **kwargs: Any) -> AIMessage:
            self.calls += 1
            return AIMessage(content=f"审核结论-{self.calls}")

    vision_cfg = replace(settings.agent.vision, model="m", base_url="https://api.example.test/v1", api_key="k")
    monkeypatch.setattr("app.agent.tools.vision.settings", replace(
        settings, agent=replace(settings.agent, vision=vision_cfg),
    ))
    fake_model = _FakeModel()
    monkeypatch.setattr("app.agent.tools.vision.get_vision_client", Mock(
        return_value=(fake_model, asyncio.Semaphore(3)),
    ))

    state = TurnAttachmentState()
    token = TURN_ATTACHMENT_STATE.set(state)
    try:
        # 1) 同轮次 encode_model_messages 多次调用只编码一次
        msgs = [HumanMessage(content=[{"type": "text", "text": "分析"}, {
            "type": "image", "url": "/slide.png", "mime_type": "image/png", "extras": {
                "attachment_id": "a1", "filename": "slide.png", "stored": "slide.png",
                "kind": "image", "mime": "image/png", "sha256": sha,
            },
        }])]
        await encode_model_messages(msgs, workspace_backend(ws))
        await encode_model_messages(msgs, workspace_backend(ws))
        assert encode_calls == 1
        with pytest.raises(ValueError, match="SHA-256"):
            att_storage.encode_image(img, sha256="0" * 64, cache=state)
        assert encode_calls == 1

        # 2) 同图重复分析复用编码，每次调用模型
        r1 = await review.ainvoke({"image_url": "slide.png", "prompt": "审核配色"})
        r2 = await review.ainvoke({"image_url": "slide.png", "prompt": "审核配色"})
        assert r1 == "审核结论-1" and r2 == "审核结论-2"
        assert fake_model.calls == 2 and encode_calls == 1

        # 3) 更换问题继续调用模型
        r3 = await review.ainvoke({"image_url": "slide.png", "prompt": "识别公式"})
        assert r3 == "审核结论-3"
        assert fake_model.calls == 3 and encode_calls == 1

        # 4) 修改图片内容后重新读取编码
        img.write_bytes(raw + b"\x00")
        r4 = await review.ainvoke({"image_url": "slide.png", "prompt": "审核配色"})
        assert r4 == "审核结论-4"
        assert fake_model.calls == 4 and encode_calls == 2
    finally:
        state.encoded.clear()
        TURN_ATTACHMENT_STATE.reset(token)
        assert not state.encoded


async def test_pure_text_turn_skips_image_encoding_and_vision_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """普通纯文本请求不触发图片编码、能力查询或视觉模型调用。"""
    from app.agent.roles.tutor import TutorAgent
    from app.agent.runtime.backend import build_backend
    from app.agent.runtime.contracts import RunOutcome
    from tests.test_context_compaction import BoundModel

    loader = Mock(side_effect=AssertionError("纯文本请求不应调用视觉客户端"))
    monkeypatch.setattr("app.agent.tools.vision.get_vision_client", loader)

    skills = tmp_path / "skills"
    skills.mkdir()
    principal = ChatPrincipal("u", "c", tmp_path / "work", tmp_path / "memory")
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2, role='tutor')
    def build_model(cfg: Any) -> BoundModel:
        """通过实际客户端创建入口提供离线模型。"""
        return BoundModel(responses=[AIMessage(content="纯文本回答")])

    monkeypatch.setattr("app.agent.roles.tutor.build_chat_model", build_model)
    agent = TutorAgent(cfg=replace(settings, skills_dir=skills))
    outcome: RunOutcome | None = None
    async for item in agent.stream_run([HumanMessage(content='解释牛顿第二定律')], principal=principal):
        if isinstance(item, RunOutcome):
            outcome = item
    assert outcome is not None and outcome.final_message.content == "纯文本回答"
    loader.assert_not_called()


@pytest.mark.parametrize("path", ["../other-user/image.png", "/../other-user/image.png", "/link.png"])
async def test_review_virtual_paths_cannot_read_other_users(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str,
) -> None:
    """视觉工具复用现有工作区路径边界，拒绝穿越及符号链接越界。"""
    from app.agent.tools.vision import build_review_tool

    workspace = tmp_path / "session"
    review = build_review_tool(workspace_backend(workspace))
    outside = tmp_path / "other-user" / "image.png"
    outside.parent.mkdir()
    outside.write_bytes(_make_png_bytes())
    (workspace / "link.png").symlink_to(outside)
    client = Mock(side_effect=AssertionError("不应发出视觉请求"))
    monkeypatch.setattr("app.agent.tools.vision.get_vision_client", client)
    with pytest.raises(ToolException, match="无法读取"):
        await review.ainvoke({"image_url": path, "prompt": "描述图片"})
    client.assert_not_called()


async def test_analysis_groups_isolated_and_unified_image_doc_lifecycle(
    test_engine: Any, temp_roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验收 6 & 7：同回答多组分析隔离、图文统一回传、Worker 独立结论、长文档章节检索、无关不登记与重生成原子替换。"""
    import fitz
    from unittest.mock import AsyncMock
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from langchain_core.messages import AIMessageChunk
    from langchain_core.outputs import ChatGenerationChunk
    from sqlmodel import select
    from sqlmodel.ext.asyncio.session import AsyncSession
    from app.agent.roles.tutor import TutorAgent
    from app.models import AttachmentAnalysis, AttachmentAnalysisItem, Conversation, Message, RunEvent
    from app.services import attachments as attachments_service
    from tests.conftest import make_test_client, run_to_end
    from tests.test_chat_api_sse import login

    def _pdf_bytes() -> bytes:
        doc = fitz.open()
        p1 = doc.new_page()
        p1.insert_text((50, 72), "Chapter 2 Memory Model\n" + ("Second chapter details about paging. " * 220))
        p2 = doc.new_page()
        p2.insert_text((50, 72), "Chapter 5 Consensus Protocol\n" + ("Fifth chapter Raft leader election term log. " * 220))
        raw = doc.tobytes()
        doc.close()
        return raw

    script_queue: list[AIMessage] = []
    worker_script_queue: list[AIMessage] = []
    captured_tutor_reqs: list[list[Any]] = []

    class UnifiedFakeModel(GenericFakeChatModel):
        """区分 Tutor 与 Worker 调用，分别按脚本返回响应。"""

        def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
            """保持脚本模型不变。"""
            return self

        async def _astream(self, messages: list[Any], stop: Any = None, **kwargs: Any) -> Any:
            """区分系统提示判断角色并弹出对应脚本响应。"""
            sys_text = str(messages[0].content) if messages else ""
            is_worker = "你是任务执行智能体" in sys_text
            if not is_worker:
                captured_tutor_reqs.append(list(messages))
                reply = script_queue.pop(0)
            else:
                reply = worker_script_queue.pop(0)
            yield ChatGenerationChunk(
                message=AIMessageChunk(
                    content=reply.content,
                    tool_call_chunks=[
                        {"name": tc["name"], "args": json.dumps(tc["args"]), "id": tc["id"], "index": i}
                        for i, tc in enumerate(reply.tool_calls)
                    ] if reply.tool_calls else [],
                ),
                generation_info={"finish_reason": "tool_calls" if reply.tool_calls else "stop"},
            )

    vision_mock = Mock(return_value=(
        Mock(ainvoke=AsyncMock(return_value=AIMessage(content="C 图视觉检查：右下角标注版本 v2.3"))),
        asyncio.Semaphore(3),
    ))
    monkeypatch.setattr("app.agent.tools.vision.get_vision_client", vision_mock)
    cfg = replace(
        settings,
        chat_workspace_dir=temp_roots[0],
        memory_dir=temp_roots[1],
        chat=replace(settings.chat, max_extract_chars=600),
        agent=replace(
            settings.agent,
            llm=replace(settings.agent.llm, image_inputs=True),
            vision=replace(settings.agent.vision, model="fake-vision", api_key="k", base_url="https://v.test/v1"),
        ),
    )
    monkeypatch.setattr("app.agent.roles.tutor.build_chat_model", lambda _cfg: UnifiedFakeModel(messages=iter([])))
    agent = TutorAgent(cfg=cfg)

    async with make_test_client(agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1]) as client:
        headers = await login(client)
        user_id = (await client.get("/api/v1/profile", headers=headers)).json()["data"]["id"]
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]

        async def upload(name: str, raw: bytes) -> dict[str, Any]:
            sha = hashlib.sha256(raw).hexdigest()
            resp = await client.post(
                "/api/v1/attachments",
                headers=headers,
                data={"conversation_id": conv, "sha256": sha},
                files={"file": (name, raw)},
            )
            assert resp.status_code == 200
            return resp.json()["data"]

        # 上传 4 张内容不同但同名的截图 A/B/C/D 和 1 份长 PDF
        img_a = await upload("shot.png", _make_png_bytes((255, 0, 0)))
        img_b = await upload("shot.png", _make_png_bytes((0, 255, 0)))
        img_c = await upload("shot.png", _make_png_bytes((0, 0, 255)))
        img_d = await upload("shot.png", _make_png_bytes((255, 255, 0)))
        pdf_doc = await upload("textbook.pdf", _pdf_bytes())

        # Turn 1：单回答内既有“A、B 联合分析”又有“review 检查 C”，且单轮直接出结果（无需额外工具调用登记）
        script_queue.extend([
            AIMessage(content="", tool_calls=[
                {"id": "rev-c", "name": "review", "args": {"image_url": f"/attachments/{img_c['id']}.png", "prompt": "检查 C 图版本标注"}},
                {"id": "rev-ext", "name": "review", "args": {"image_url": "https://example.test/ext.png", "prompt": "外部图检查"}},
            ]),
            AIMessage(
                content=(
                    "A 与 B 联合对比：A 偏红，B 偏绿；同时 C 图右下角版本为 v2.3。\n"
                    f"<attachment_analyses>[{{\"attachment_ids\":[\"{img_a['id']}\",\"{img_b['id']}\"],\"scope\":\"multi\",\"focus\":\"对比 A 与 B 的色域\"}}]</attachment_analyses>"
                ),
            ),
        ])
        r1 = await run_to_end(
            client,
            f"/api/v1/conversations/{conv}/runs",
            headers=headers,
            json={
                "action": "send",
                "content": [
                    {"type": "text", "text": "对比 A 和 B，再用视觉工具看 C"},
                    {"type": "image", "attachment_id": img_a["id"]},
                    {"type": "image", "attachment_id": img_b["id"]},
                    {"type": "image", "attachment_id": img_c["id"]},
                ],
            },
        )
        assert r1.status_code == 200
        # 确认主模型收到了内联图片身份标签，无需先调 find_attachments
        first_user_blocks = captured_tutor_reqs[0][-1].content
        assert any(isinstance(b, dict) and f"attachment_id={img_a['id']}" in str(b.get("text", "")) for b in first_user_blocks)
        assert any(isinstance(b, dict) and f"attachment_id={img_b['id']}" in str(b.get("text", "")) for b in first_user_blocks)
        # 确认最终展示消息剥离了 <attachment_analyses> 内部标注
        msgs_t1 = (await client.get(f"/api/v1/conversations/{conv}/messages", headers=headers)).json()["data"]
        assert "<attachment_analyses>" not in msgs_t1[-1]["content"][0]["text"]

        # Turn 2：同一次回答包含“两组不同的多图比较”：(A, B) 与 (C, D)
        script_queue.append(
            AIMessage(
                content=(
                    "第一组对比完成；第二组对比完成。\n"
                    "<attachment_analyses>["
                    f"{{\"attachment_ids\":[\"{img_a['id']}\",\"{img_b['id']}\"],\"scope\":\"multi\",\"focus\":\"第二轮 A-B 构图比较\",\"result\":\"A-B 构图一致\"}},"
                    f"{{\"attachment_ids\":[\"{img_c['id']}\",\"{img_d['id']}\"],\"scope\":\"multi\",\"focus\":\"第二轮 C-D 配色比较\",\"result\":\"C 蓝 D 黄\"}}"
                    "]</attachment_analyses>"
                ),
            ),
        )
        r2 = await run_to_end(
            client,
            f"/api/v1/conversations/{conv}/runs",
            headers=headers,
            json={
                "action": "send",
                "content": [
                    {"type": "text", "text": "分别比较 A/B 和 C/D"},
                    {"type": "image", "attachment_id": img_a["id"]},
                    {"type": "image", "attachment_id": img_b["id"]},
                    {"type": "image", "attachment_id": img_c["id"]},
                    {"type": "image", "attachment_id": img_d["id"]},
                ],
            },
        )
        assert r2.status_code == 200

        # Turn 3：仅附图但回答与图片无关 -> 不得登记任何分析
        script_queue.append(AIMessage(content="今天天气晴朗，适合复习。"))
        await run_to_end(
            client,
            f"/api/v1/conversations/{conv}/runs",
            headers=headers,
            json={
                "action": "send",
                "content": [
                    {"type": "text", "text": "顺便问下今天适合学习吗"},
                    {"type": "image", "attachment_id": img_d["id"]},
                ],
            },
        )

        # Turn 4：长 PDF 首次问第二章（Tutor 直接分析）+ Worker 读取第五章返回独立结论
        script_queue.extend([
            AIMessage(content="", tool_calls=[{
                "id": "task-w1", "name": "task",
                "args": {"subagent_type": "worker", "description": f"检索文档 {pdf_doc['id']} 第五章并总结 Raft 结论"},
            }]),
            AIMessage(
                content=(
                    "综合回复：第二章讲解分页内存模型；同时采纳 Worker 的第五章总结。\n"
                    f"<attachment_analyses>[{{\"attachment_ids\":[\"{pdf_doc['id']}\"],\"focus\":\"第二章分页内存解释\"}}]</attachment_analyses>"
                ),
            ),
        ])
        worker_script_queue.extend([
            AIMessage(content="", tool_calls=[{
                "id": "sd-5", "name": "search_document",
                "args": {"attachment_id": pdf_doc["id"], "query": "Chapter 5 Raft leader election"},
            }]),
            AIMessage(
                content=(
                    "Worker 独立结论：第五章描述 Raft 共识协议的 leader election 与 term log。\n"
                    f"<attachment_analyses>[{{\"attachment_ids\":[\"{pdf_doc['id']}\"],\"focus\":\"第五章 Raft 共识总结\"}}]</attachment_analyses>"
                ),
            ),
        ])
        r4 = await run_to_end(
            client,
            f"/api/v1/conversations/{conv}/runs",
            headers=headers,
            json={
                "action": "send",
                "content": [
                    {"type": "text", "text": "解释第二章分页并让 Worker 总结第五章 Raft"},
                    {"type": "file", "attachment_id": pdf_doc["id"]},
                ],
            },
        )
        assert r4.status_code == 200

        # 检查当前所有已确认分析分组（注意查询边界需传大于全部助手消息的 max_user_message_id）
        async with AsyncSession(test_engine, expire_on_commit=False) as session:
            all_msgs = (await session.exec(
                select(Message).where(Message.conversation_id == conv).order_by(Message.id)
            )).all()
            future_boundary = (all_msgs[-1].id or 0) + 100

            q_a = await attachments_service.query_conversation_attachments(
                session, user_id=user_id, conversation_id=conv, max_user_message_id=future_boundary,
                attachment_id=img_a["id"], include_analyses=True,
            )
            q_c = await attachments_service.query_conversation_attachments(
                session, user_id=user_id, conversation_id=conv, max_user_message_id=future_boundary,
                attachment_id=img_c["id"], include_analyses=True,
            )
            q_pdf = await attachments_service.query_conversation_attachments(
                session, user_id=user_id, conversation_id=conv, max_user_message_id=future_boundary,
                attachment_id=pdf_doc["id"], include_analyses=True,
            )

        # 验收 6：A 的两次分析都只关联 (A, B)，绝不串入 C 或 D
        a_analyses = q_a.items[0].analyses
        assert len(a_analyses) == 2
        assert all(rec.related_attachment_ids == (img_a["id"], img_b["id"]) for rec in a_analyses)
        assert a_analyses[0].question == "对比 A 与 B 的色域"
        assert a_analyses[1].result == "A-B 构图一致"

        # 验收 6：C 同时保留 Turn 1 的 review(C) 和 Turn 2 的 (C, D) 对比，绝不串入 A/B
        c_analyses = q_c.items[0].analyses
        assert len(c_analyses) == 2
        assert c_analyses[0].source == "review" and c_analyses[0].related_attachment_ids == (img_c["id"],)
        assert "v2.3" in c_analyses[0].result
        assert c_analyses[1].related_attachment_ids == (img_c["id"], img_d["id"])
        assert c_analyses[1].result == "C 蓝 D 黄"

        # 验收 7：PDF 同时保留 Worker 独立结论（不被 Tutor 整段回答替代）和 Tutor 第二章分析
        pdf_analyses = q_pdf.items[0].analyses
        assert len(pdf_analyses) == 2
        worker_rec = next(r for r in pdf_analyses if r.agent == "worker")
        tutor_rec = next(r for r in pdf_analyses if r.agent == "tutor")
        assert "Raft 共识协议" in worker_rec.result and "综合回复" not in worker_rec.result
        assert "第二章讲解分页" in tutor_rec.result

        # 验收 7：重生成失败时保留旧答案与旧分析，重生成成功后原子替换旧答案与旧分析
        script_queue.append(AIMessage(content=""))  # 空回答触发失败
        r_regen_fail = await run_to_end(
            client,
            f"/api/v1/conversations/{conv}/runs",
            headers=headers,
            json={"action": "regenerate"},
        )
        assert r_regen_fail.status_code == 200
        async with AsyncSession(test_engine, expire_on_commit=False) as session:
            q_pdf_after_fail = await attachments_service.query_conversation_attachments(
                session, user_id=user_id, conversation_id=conv, max_user_message_id=future_boundary + 50,
                attachment_id=pdf_doc["id"], include_analyses=True,
            )
            assert len(q_pdf_after_fail.items[0].analyses) == 2  # 旧分析完整保留

        # 重生成成功：在重生成期间 find_attachments 不能读到正被替换的旧分析
        regen_seen_analyses: list[int] = []
        script_queue.extend([
            AIMessage(content="", tool_calls=[{
                "id": "find-during-regen", "name": "find_attachments",
                "args": {"attachment_id": pdf_doc["id"], "include_analyses": True},
            }]),
            AIMessage(
                content=(
                    "重生成后的全新第二章分析。\n"
                    f"<attachment_analyses>[{{\"attachment_ids\":[\"{pdf_doc['id']}\"],\"focus\":\"重生成第二章结论\"}}]</attachment_analyses>"
                ),
            ),
        ])
        r_regen_ok = await run_to_end(
            client,
            f"/api/v1/conversations/{conv}/runs",
            headers=headers,
            json={"action": "regenerate"},
        )
        assert r_regen_ok.status_code == 200
        # 核实重生成步骤中 find_attachments 工具返回里的 analysis_count 为 0（看不到正被替换的旧答案）
        tool_resp_msgs = [
            m for req in captured_tutor_reqs[-1:] for m in req
            if getattr(m, "type", "") == "tool" and getattr(m, "tool_call_id", "") == "find-during-regen"
        ]
        assert tool_resp_msgs
        parsed_regen_find = json.loads(tool_resp_msgs[0].content)
        assert parsed_regen_find["items"][0]["analysis_count"] == 0

        async with AsyncSession(test_engine, expire_on_commit=False) as session:
            q_pdf_after_ok = await attachments_service.query_conversation_attachments(
                session, user_id=user_id, conversation_id=conv, max_user_message_id=future_boundary + 100,
                attachment_id=pdf_doc["id"], include_analyses=True,
            )
            assert len(q_pdf_after_ok.items[0].analyses) == 1
            assert q_pdf_after_ok.items[0].analyses[0].question == "重生成第二章结论"

            # 零 Base64 落库检查（覆盖全部核心表）
            conv_row = await session.get(Conversation, conv)
            rows_all = (await session.exec(select(Message).where(Message.conversation_id == conv))).all()
            events_all = (await session.exec(select(RunEvent))).all()
            analyses_all = (await session.exec(select(AttachmentAnalysis))).all()
            dumped = json.dumps(
                [
                    conv_row.model_dump(mode="json") if conv_row else {},
                    *[m.model_dump(mode="json") for m in rows_all],
                    *[e.model_dump(mode="json") for e in events_all],
                    *[a.model_dump(mode="json") for a in analyses_all],
                ],
                ensure_ascii=False,
            )
            assert "data:image/" not in dumped and "iVBORw0KGgo" not in dumped


async def test_long_conversation_sql_avoids_full_message_scan_and_unrequested_analysis_text(
    test_engine: Any, temp_roots: tuple[Path, Path],
) -> None:
    """验收 9：长会话下普通聊天与按附件 ID 查找不扫描全会话消息，不请求分析正文时不读取正文列。"""
    from sqlalchemy import event
    from sqlmodel.ext.asyncio.session import AsyncSession
    from app.models import Attachment, AttachmentAnalysis, AttachmentAnalysisItem, Message, User
    from app.repositories import chat as repo
    from app.schemas.chat import SendRunReq
    from app.services import attachments as attachments_service
    from app.services.runs import RunService
    from tests.test_chat_api_sse import ScriptAgent

    async with AsyncSession(test_engine, expire_on_commit=False) as session:
        user = User(email="sqlcheck@example.com", username="SqlCheck", password_hash="unused")
        session.add(user)
        await session.flush()
        conv = await repo.create_conversation(session, user.id, "长会话性能测试")
        # 创建 10 个附件并写入 60 轮消息（120 行 messages）
        att_list: list[Attachment] = []
        for idx in range(10):
            att = Attachment(
                conversation_id=conv.id,
                filename=f"doc-{idx}.png",
                ext=".png",
                kind="image",
                mime="image/png",
                size=100,
                sha256=f"{idx:064x}",
                stored=f"attachments/att-{idx}.png",
            )
            session.add(att)
            att_list.append(att)
        await session.flush()

        first_att_msg_id = 0
        last_assistant_id = 0
        for turn in range(60):
            content: list[dict[str, Any]] = [{"type": "text", "text": f"第 {turn + 1} 轮普通文本问题"}]
            atts_map = None
            if turn < 10:
                att = att_list[turn]
                content.append({"type": "image", "attachment_id": att.id})
                atts_map = {att.id: att}
            u_msg = await repo.save_user_turn(session, conv, content=content, attachments_by_id=atts_map)
            if turn == 4:
                first_att_msg_id = u_msg.id or 0
            a_msg = Message(
                conversation_id=conv.id,
                role="assistant",
                content=[{"type": "text", "text": f"第 {turn + 1} 轮回答"}],
                status="completed",
            )
            session.add(a_msg)
            await session.flush()
            last_assistant_id = a_msg.id or 0
            if turn < 15:
                # 给第 5 个附件写入 15 条超长历史分析
                analysis = AttachmentAnalysis(
                    conversation_id=conv.id,
                    user_message_id=first_att_msg_id or (u_msg.id or 0),
                    assistant_message_id=a_msg.id or 0,
                    run_id=f"run-seed-{turn}",
                    source="review",
                    agent="tutor",
                    scope="single",
                    prompt=f"历史问题-{turn}",
                    result_text=f"超长分析正文-{turn}-" + ("X" * 500),
                )
                session.add(analysis)
                await session.flush()
                session.add(AttachmentAnalysisItem(
                    analysis_id=analysis.id or 0,
                    attachment_id=att_list[4].id,
                    position=1,
                ))
        # 写入超大历史快照 context_messages / input_context，验证附件查询不会加载这两份 JSON 列。
        conv.context_messages = [{"type": "human", "data": {"content": "超大历史快照" * 1000}}]
        conv.input_context = [{"type": "human", "data": {"content": "超大输入快照" * 1000}}]
        session.add(conv)

        # 增加一份可检索文档与一份“已上传但未随消息发送”的附件，以及另一用户与另一会话。
        doc_att = Attachment(
            conversation_id=conv.id,
            filename="manual.txt",
            ext=".txt",
            kind="text",
            mime="text/plain",
            size=64,
            sha256="d" * 64,
            stored="attachments/manual.txt",
            extracted_path="attachments/manual.extracted.md",
            text_length=48,
        )
        unsent_att = Attachment(
            conversation_id=conv.id,
            filename="unsent.txt",
            ext=".txt",
            kind="text",
            mime="text/plain",
            size=32,
            sha256="e" * 64,
            stored="attachments/unsent.txt",
            extracted_path="attachments/unsent.extracted.md",
            text_length=20,
        )
        other_user = User(email="other-sql@example.com", username="OtherSql", password_hash="unused")
        session.add(doc_att)
        session.add(unsent_att)
        session.add(other_user)
        await session.flush()
        other_conv = await repo.create_conversation(session, user.id, "同用户另一会话")
        doc_msg = await repo.save_user_turn(
            session, conv,
            content=[{"type": "text", "text": "查手册第三节"}, {"type": "file", "attachment_id": doc_att.id}],
            attachments_by_id={doc_att.id: doc_att},
        )
        last_assistant_id = max(last_assistant_id, doc_msg.id or 0)
        await session.commit()
        user_id, conv_id, target_att_id = user.id, conv.id, att_list[4].id
        doc_att_id, unsent_att_id = doc_att.id, unsent_att.id
        other_user_id, other_conv_id = other_user.id, other_conv.id

    ws_att_dir = temp_roots[0] / user_id / conv_id / "attachments"
    ws_att_dir.mkdir(parents=True, exist_ok=True)
    (ws_att_dir / "manual.extracted.md").write_text("# 第三节\n分布式锁与租约机制说明。", encoding="utf-8")
    (ws_att_dir / "unsent.extracted.md").write_text("未发送文档机密正文", encoding="utf-8")

    executed_sql: list[str] = []

    def capture_sql(conn: Any, cursor: Any, statement: str, parameters: Any, context: Any, executemany: Any) -> None:
        """收集底层 SQL 语句用于验证查询形态。"""
        executed_sql.append(statement)

    event.listen(test_engine.sync_engine, "before_cursor_execute", capture_sql)
    try:
        # 1) 普通纯文本提问启动并加载上下文：不扫描全会话消息，也不预加载 message_attachments / attachments
        agent = ScriptAgent()
        agent.cfg = replace(settings, chat_workspace_dir=temp_roots[0], memory_dir=temp_roots[1])
        service = RunService(agent=agent)
        async with AsyncSession(test_engine, expire_on_commit=False) as session:
            run = await service.start_run(
                session,
                user_id=user_id,
                conversation_id=conv_id,
                payload=SendRunReq(action="send", content=[{"type": "text", "text": "纯文本续问"}]),
            )
        # 等待运行完成
        task = service._tasks.get(run.id)
        if task is not None:
            await task

        plain_selects = [s for s in executed_sql if s.lstrip().upper().startswith("SELECT")]
        # 绝不出现“加载全会话用户消息列表”的查询（没有 LIMIT 的 messages 列表查询）
        full_user_msg_scans = [
            s for s in plain_selects
            if "FROM messages" in s and "messages.role =" in s and "LIMIT" not in s.upper()
        ]
        assert not full_user_msg_scans, f"普通聊天触发了全会话用户消息扫描: {full_user_msg_scans}"
        assert not any("message_attachments" in s for s in plain_selects), (
            f"普通纯文本聊天不应查询 message_attachments: {plain_selects}"
        )

        # 2) 按附件 ID 查找且 include_analyses=False：不扫描 messages 表，且不读取 result_text / prompt
        executed_sql.clear()
        async with AsyncSession(test_engine, expire_on_commit=False) as session:
            res_no_text = await attachments_service.query_conversation_attachments(
                session,
                user_id=user_id,
                conversation_id=conv_id,
                max_user_message_id=last_assistant_id + 100,
                attachment_id=target_att_id,
                include_analyses=False,
            )
        assert len(res_no_text.items) == 1
        assert res_no_text.items[0].analysis_count == 15
        assert res_no_text.items[0].analyses == ()
        id_selects = [s for s in executed_sql if s.lstrip().upper().startswith("SELECT")]
        assert not any("conversations.context_messages" in s or "conversations.input_context" in s for s in id_selects), (
            f"附件权限校验不应加载历史快照 JSON 列: {id_selects}"
        )
        assert not any("messages.content" in s for s in id_selects), (
            f"按 ID 查找不应读取 messages.content: {id_selects}"
        )
        assert not any("attachment_analyses.result_text" in s or "attachment_analyses.prompt" in s for s in id_selects), (
            f"include_analyses=False 不应读取分析正文列: {id_selects}"
        )

        # 3) 通过真实 find_attachments 与 search_document 工具验证 SQL 不加载历史快照，且隔离未发送/跨会话/跨用户/软删除
        from langchain_core.tools import ToolException
        from app.agent.tools.attachments import build_find_attachments_tool, build_search_document_tool

        async def finder(**kwargs: Any) -> Any:
            async with AsyncSession(test_engine, expire_on_commit=False) as s:
                return await attachments_service.query_conversation_attachments(
                    s, user_id=user_id, conversation_id=conv_id,
                    max_user_message_id=last_assistant_id + 100, **kwargs,
                )

        ws_dir = temp_roots[0] / user_id / conv_id
        find_tool = build_find_attachments_tool(finder)
        search_tool = build_search_document_tool(finder, workspace_backend(ws_dir))

        executed_sql.clear()
        found_json = json.loads(await find_tool.ainvoke({"attachment_id": target_att_id, "include_analyses": False}))
        assert len(found_json["items"]) == 1
        search_out = await search_tool.ainvoke({"attachment_id": doc_att_id, "query": "分布式锁"})
        assert "分布式锁与租约机制说明" in search_out
        tool_selects = [s for s in executed_sql if s.lstrip().upper().startswith("SELECT")]
        assert not any("conversations.context_messages" in s or "conversations.input_context" in s for s in tool_selects), (
            f"find_attachments / search_document 不应加载会话历史快照列: {tool_selects}"
        )
        assert not any("attachment_analyses.result_text" in s or "attachment_analyses.prompt" in s for s in tool_selects)

        # 未发送附件、不同用户、不同会话及软删除会话均不可见
        unsent_res = json.loads(await find_tool.ainvoke({"attachment_id": unsent_att_id}))
        assert unsent_res["items"] == []
        with pytest.raises(ToolException):
            await search_tool.ainvoke({"attachment_id": unsent_att_id, "query": "机密"})
        async with AsyncSession(test_engine, expire_on_commit=False) as session:
            with pytest.raises(repo.ConversationNotFoundError):
                await attachments_service.query_conversation_attachments(
                    session, user_id=other_user_id, conversation_id=conv_id,
                    max_user_message_id=last_assistant_id + 100, attachment_id=target_att_id,
                )
            other_conv_res = await attachments_service.query_conversation_attachments(
                session, user_id=user_id, conversation_id=other_conv_id,
                max_user_message_id=last_assistant_id + 100, attachment_id=target_att_id,
            )
            assert other_conv_res.items == ()

        # 4) 按需读取分析时严格遵守 analyses_limit 上限
        executed_sql.clear()
        async with AsyncSession(test_engine, expire_on_commit=False) as session:
            res_bounded = await attachments_service.query_conversation_attachments(
                session,
                user_id=user_id,
                conversation_id=conv_id,
                max_user_message_id=last_assistant_id + 100,
                attachment_id=target_att_id,
                include_analyses=True,
                analyses_limit=3,
            )
        assert res_bounded.items[0].analysis_count == 15
        assert len(res_bounded.items[0].analyses) == 3

        # 软删除会话后权限校验立即拒绝
        from app.core.database import utcnow
        from app.models import Conversation
        async with AsyncSession(test_engine, expire_on_commit=False) as session:
            c_del = await session.get(Conversation, conv_id)
            assert c_del is not None
            c_del.deleted_at = utcnow()
            session.add(c_del)
            await session.commit()
        async with AsyncSession(test_engine, expire_on_commit=False) as session:
            with pytest.raises(repo.ConversationNotFoundError):
                await attachments_service.query_conversation_attachments(
                    session, user_id=user_id, conversation_id=conv_id,
                    max_user_message_id=last_assistant_id + 100, attachment_id=target_att_id,
                )
    finally:
        event.remove(test_engine.sync_engine, "before_cursor_execute", capture_sql)


async def test_joint_analysis_complete_sources_and_independent_group_results(
    test_engine: Any, temp_roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回归 4 & 5：联合分析禁止缩小来源集合，多组独立分析必须各自带结果且 Worker 归属自身回执。"""
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from langchain_core.messages import AIMessageChunk
    from langchain_core.outputs import ChatGenerationChunk
    from sqlmodel import select
    from sqlmodel.ext.asyncio.session import AsyncSession
    from app.agent.runtime.contracts import AttachmentAnalysisDraft
    from app.agent.roles.tutor import TutorAgent
    from app.models import Message
    from app.services import attachments as attachments_service
    from tests.conftest import make_test_client, run_to_end
    from tests.test_chat_api_sse import login

    tutor_queue: list[AIMessage] = []
    worker_queue: list[AIMessage] = []

    class DualRoleModel(GenericFakeChatModel):
        """按系统提示词区分 Tutor 与 Worker 返回确定脚本。"""

        def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
            return self

        async def _astream(self, messages: list[Any], stop: Any = None, **kwargs: Any) -> Any:
            sys_text = str(messages[0].content) if messages else ""
            reply = worker_queue.pop(0) if "你是任务执行智能体" in sys_text else tutor_queue.pop(0)
            yield ChatGenerationChunk(
                message=AIMessageChunk(
                    content=reply.content,
                    tool_call_chunks=[
                        {"name": tc["name"], "args": json.dumps(tc["args"]), "id": tc["id"], "index": i}
                        for i, tc in enumerate(reply.tool_calls)
                    ] if reply.tool_calls else [],
                ),
                generation_info={"finish_reason": "tool_calls" if reply.tool_calls else "stop"},
            )

    cfg = replace(
        settings,
        chat_workspace_dir=temp_roots[0],
        memory_dir=temp_roots[1],
        agent=replace(settings.agent, llm=replace(settings.agent.llm, image_inputs=True)),
    )
    monkeypatch.setattr("app.agent.roles.tutor.build_chat_model", lambda _cfg: DualRoleModel(messages=iter([])))
    agent = TutorAgent(cfg=cfg)

    async with make_test_client(agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1]) as client:
        headers = await login(client)
        user_id = (await client.get("/api/v1/profile", headers=headers)).json()["data"]["id"]
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]

        async def upload(name: str, raw: bytes) -> dict[str, Any]:
            resp = await client.post(
                "/api/v1/attachments",
                headers=headers,
                data={"conversation_id": conv, "sha256": hashlib.sha256(raw).hexdigest()},
                files={"file": (name, raw)},
            )
            assert resp.status_code == 200
            return resp.json()["data"]

        img_a = await upload("a.png", _make_png_bytes((200, 10, 10)))
        img_b = await upload("b.png", _make_png_bytes((10, 200, 10)))
        img_c = await upload("c.png", _make_png_bytes((10, 10, 200)))

        # Turn 1：先发送 A、B、C（纯回复无分析标注），让三张图均进入会话已发送边界。
        tutor_queue.append(AIMessage(content="已收到三张图片。"))
        await run_to_end(client, f"/api/v1/conversations/{conv}/runs", headers=headers, json={
            "action": "send",
            "content": [
                {"type": "text", "text": "先存三张图"},
                {"type": "image", "attachment_id": img_a["id"]},
                {"type": "image", "attachment_id": img_b["id"]},
                {"type": "image", "attachment_id": img_c["id"]},
            ],
        })

        # Turn 2（回归 4）：只读 A，却声明比较 [A, B] -> 整组拒绝，不得缩集合存到 A 名下。
        tutor_queue.append(AIMessage(content=(
            "A 与 B 比较结果：A 更清晰。\n"
            f"<attachment_analyses>[{{\"attachment_ids\":[\"{img_a['id']}\",\"{img_b['id']}\"],\"focus\":\"仅读A宣称比AB\",\"result\":\"不该落库\"}}]</attachment_analyses>"
        )))
        await run_to_end(client, f"/api/v1/conversations/{conv}/runs", headers=headers, json={
            "action": "send",
            "content": [{"type": "text", "text": "对比 A 和 B"}, {"type": "image", "attachment_id": img_a["id"]}],
        })

        # Turn 3（回归 4）：完整读取 A 和 B -> 联合分析完整落库（scope=multi，关联 A、B）。
        tutor_queue.append(AIMessage(content=(
            "完整对比结果：A 偏红，B 偏绿。\n"
            f"<attachment_analyses>[{{\"attachment_ids\":[\"{img_a['id']}\",\"{img_b['id']}\"],\"focus\":\"完整对比AB\"}}]</attachment_analyses>"
        )))
        await run_to_end(client, f"/api/v1/conversations/{conv}/runs", headers=headers, json={
            "action": "send",
            "content": [
                {"type": "text", "text": "完整对比 A 和 B"},
                {"type": "image", "attachment_id": img_a["id"]},
                {"type": "image", "attachment_id": img_b["id"]},
            ],
        })

        # Turn 4（回归 4）：只读 A 和 C（未读 B），声明一组无效 [A, B] 与另一组有效 [C] -> 无效组拒存、C 正常存。
        tutor_queue.append(AIMessage(content=(
            "处理了两组。\n"
            "<attachment_analyses>["
            f"{{\"attachment_ids\":[\"{img_a['id']}\",\"{img_b['id']}\"],\"focus\":\"无效对比\",\"result\":\"绝不入库\"}},"
            f"{{\"attachment_ids\":[\"{img_c['id']}\"],\"focus\":\"C有效分析\",\"result\":\"C独立有效结论\"}}"
            "]</attachment_analyses>"
        )))
        await run_to_end(client, f"/api/v1/conversations/{conv}/runs", headers=headers, json={
            "action": "send",
            "content": [
                {"type": "text", "text": "分析 A 和 C"},
                {"type": "image", "attachment_id": img_a["id"]},
                {"type": "image", "attachment_id": img_c["id"]},
            ],
        })

        # Turn 5（回归 5）：多组均带独立 result -> 查询 A 只得 A 结论，查询 B 只得 B 结论。
        tutor_queue.append(AIMessage(content=(
            "汇总：A 是柱状图，B 是折线图。\n"
            "<attachment_analyses>["
            f"{{\"attachment_ids\":[\"{img_a['id']}\"],\"focus\":\"独立看A\",\"result\":\"仅属于A的结论\"}},"
            f"{{\"attachment_ids\":[\"{img_b['id']}\"],\"focus\":\"独立看B\",\"result\":\"仅属于B的结论\"}}"
            "]</attachment_analyses>"
        )))
        await run_to_end(client, f"/api/v1/conversations/{conv}/runs", headers=headers, json={
            "action": "send",
            "content": [
                {"type": "text", "text": "分别总结 A 和 B"},
                {"type": "image", "attachment_id": img_a["id"]},
                {"type": "image", "attachment_id": img_b["id"]},
            ],
        })

        # Turn 6（回归 5）：多组仅一组缺 result（A 缺 result，B 带 result）-> A 丢弃、B 保留。
        tutor_queue.append(AIMessage(content=(
            "本轮混合正文：包含 A 杂项与 B 杂项。\n"
            "<attachment_analyses>["
            f"{{\"attachment_ids\":[\"{img_a['id']}\"],\"focus\":\"缺结果A\"}},"
            f"{{\"attachment_ids\":[\"{img_b['id']}\"],\"focus\":\"有结果B\",\"result\":\"B第二轮独立结果\"}}"
            "]</attachment_analyses>"
        )))
        await run_to_end(client, f"/api/v1/conversations/{conv}/runs", headers=headers, json={
            "action": "send",
            "content": [
                {"type": "text", "text": "再分别看 A 和 B"},
                {"type": "image", "attachment_id": img_a["id"]},
                {"type": "image", "attachment_id": img_b["id"]},
            ],
        })

        # Turn 7（回归 5）：一组缺 result（A），另一组无效（未读 B）-> 不得因另一组被丢弃而把 A 升级为引用全文。
        tutor_queue.append(AIMessage(content=(
            "不应被 A 继承的混合全文。\n"
            "<attachment_analyses>["
            f"{{\"attachment_ids\":[\"{img_a['id']}\"],\"focus\":\"不应升级A\"}},"
            f"{{\"attachment_ids\":[\"{img_b['id']}\"],\"focus\":\"未读B\",\"result\":\"无效\"}}"
            "]</attachment_analyses>"
        )))
        await run_to_end(client, f"/api/v1/conversations/{conv}/runs", headers=headers, json={
            "action": "send",
            "content": [{"type": "text", "text": "仅看 A"}, {"type": "image", "attachment_id": img_a["id"]}],
        })

        # Turn 8（回归 5）：Worker 独立结论（单组归属 Worker 回执，多组缺 result 丢弃）且用户可见消息不含标注。
        tutor_queue.extend([
            AIMessage(content="", tool_calls=[{
                "id": "w-single", "name": "task",
                "args": {"subagent_type": "worker", "description": f"读取 /attachments/{img_c['id']}.png 并给出独立结论"},
            }]),
            AIMessage(content="", tool_calls=[{
                "id": "w-multi", "name": "task",
                "args": {"subagent_type": "worker", "description": f"分别读取 /attachments/{img_a['id']}.png 和 /attachments/{img_b['id']}.png"},
            }]),
            AIMessage(content="Tutor 最终总结：已整合 Worker 结果。"),
        ])
        worker_queue.extend([
            # Worker 1：单组省略 result -> 保存 Worker 自身回执（而非 Tutor 最终总结）
            AIMessage(content="", tool_calls=[{
                "id": "rf-c", "name": "read_file", "args": {"file_path": f"/attachments/{img_c['id']}.png"},
            }]),
            AIMessage(content=(
                "Worker对C的独立回执正文\n"
                f"<attachment_analyses>[{{\"attachment_ids\":[\"{img_c['id']}\"],\"focus\":\"Worker单组C\"}}]</attachment_analyses>"
            )),
            # Worker 2：多组中 A 有 result、B 缺 result -> 仅保存 Worker-A，B 丢弃
            AIMessage(content="", tool_calls=[
                {"id": "rf-a", "name": "read_file", "args": {"file_path": f"/attachments/{img_a['id']}.png"}},
                {"id": "rf-b", "name": "read_file", "args": {"file_path": f"/attachments/{img_b['id']}.png"}},
            ]),
            AIMessage(content=(
                "Worker 多组汇总正文\n"
                "<attachment_analyses>["
                f"{{\"attachment_ids\":[\"{img_a['id']}\"],\"focus\":\"Worker多组A\",\"result\":\"Worker-A独立结论\"}},"
                f"{{\"attachment_ids\":[\"{img_b['id']}\"],\"focus\":\"Worker多组缺结果B\"}}"
                "]</attachment_analyses>"
            )),
        ])
        await run_to_end(client, f"/api/v1/conversations/{conv}/runs", headers=headers, json={
            "action": "send",
            "content": [{"type": "text", "text": "委派 Worker 检查附件"}],
        })

        # 确认展示消息不含任何 <attachment_analyses> 内部标注
        ui_msgs = (await client.get(f"/api/v1/conversations/{conv}/messages", headers=headers)).json()["data"]
        assert all("<attachment_analyses>" not in json.dumps(m["content"], ensure_ascii=False) for m in ui_msgs)

        async with AsyncSession(test_engine, expire_on_commit=False) as session:
            all_msgs = (await session.exec(select(Message).where(Message.conversation_id == conv).order_by(Message.id))).all()
            boundary = (all_msgs[-1].id or 0) + 100
            qa = (await attachments_service.query_conversation_attachments(
                session, user_id=user_id, conversation_id=conv, max_user_message_id=boundary,
                attachment_id=img_a["id"], include_analyses=True, analyses_limit=20,
            )).items[0].analyses
            qb = (await attachments_service.query_conversation_attachments(
                session, user_id=user_id, conversation_id=conv, max_user_message_id=boundary,
                attachment_id=img_b["id"], include_analyses=True, analyses_limit=20,
            )).items[0].analyses
            qc = (await attachments_service.query_conversation_attachments(
                session, user_id=user_id, conversation_id=conv, max_user_message_id=boundary,
                attachment_id=img_c["id"], include_analyses=True, analyses_limit=20,
            )).items[0].analyses

            # A 应仅有 3 条有效记录：Turn 3 完整 (A, B)、Turn 5 独立 A、Turn 8 Worker-A
            assert [(r.scope, r.related_attachment_ids, r.agent, r.result) for r in qa] == [
                ("multi", (img_a["id"], img_b["id"]), "tutor", "完整对比结果：A 偏红，B 偏绿。"),
                ("single", (img_a["id"],), "tutor", "仅属于A的结论"),
                ("single", (img_a["id"],), "worker", "Worker-A独立结论"),
            ]
            # B 应仅有 3 条有效记录：Turn 3 完整 (A, B)、Turn 5 独立 B、Turn 6 有结果 B（Turn 8 Worker 缺结果 B 被拒）
            assert [(r.scope, r.related_attachment_ids, r.agent, r.result) for r in qb] == [
                ("multi", (img_a["id"], img_b["id"]), "tutor", "完整对比结果：A 偏红，B 偏绿。"),
                ("single", (img_b["id"],), "tutor", "仅属于B的结论"),
                ("single", (img_b["id"],), "tutor", "B第二轮独立结果"),
            ]
            # C 应有 2 条有效记录：Turn 4 独立 C、Turn 8 Worker 单组回执（非 Tutor 正文）
            assert [(r.scope, r.related_attachment_ids, r.agent, r.result) for r in qc] == [
                ("single", (img_c["id"],), "tutor", "C独立有效结论"),
                ("single", (img_c["id"],), "worker", "Worker对C的独立回执正文"),
            ]

            # Service 持久化边界直接验证：联合草稿含非法附件时拒绝整组，绝不缩集合存单附件。
            saved_direct = await attachments_service.save_attachment_analyses(
                session,
                conversation_id=conv,
                user_message_id=all_msgs[-2].id or 0,
                assistant_message_id=all_msgs[-1].id or 0,
                run_id="direct-boundary-check",
                drafts=(
                    AttachmentAnalysisDraft(
                        attachment_ids=(img_a["id"], "not-in-conv"),
                        source="model",
                        agent="tutor",
                        scope="multi",
                        prompt="非法联合",
                        result_text="不应保存",
                    ),
                    AttachmentAnalysisDraft(
                        attachment_ids=(img_c["id"],),
                        source="model",
                        agent="tutor",
                        scope="single",
                        prompt="合法单组",
                        result_text="允许保存",
                    ),
                ),
                allowed_attachment_ids=frozenset({img_a["id"], img_c["id"]}),
            )
            assert len(saved_direct) == 1
            assert saved_direct[0].scope == "single" and saved_direct[0].result_text == "允许保存"


async def test_unavailable_documents_not_marked_read_until_tool_evidence(
    test_engine: Any, temp_roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回归 6：无文字层 PDF、提取失败文档与空正文仅靠状态说明不能归档，通过工具实得内容后允许归档。"""
    import sys
    import fitz
    from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
    from langchain_core.messages import AIMessageChunk
    from langchain_core.outputs import ChatGenerationChunk
    from sqlmodel import select
    from sqlmodel.ext.asyncio.session import AsyncSession
    from app.agent.harness.context.images import CONTENT_EXCERPT, CONTENT_FULL, CONTENT_UNAVAILABLE
    from app.agent.roles.tutor import TutorAgent
    from app.models import Attachment, Message
    from app.services import attachments as attachments_service
    from app.services.inputs import build_user_message
    from tests.conftest import make_test_client, run_to_end
    from tests.test_chat_api_sse import login

    def _blank_pdf_bytes() -> bytes:
        doc = fitz.open()
        doc.new_page()
        raw = doc.tobytes()
        doc.close()
        return raw

    script: list[AIMessage] = []

    class DocFakeModel(GenericFakeChatModel):
        """按脚本输出回复。"""

        def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
            return self

        async def _astream(self, messages: list[Any], stop: Any = None, **kwargs: Any) -> Any:
            reply = script.pop(0)
            yield ChatGenerationChunk(
                message=AIMessageChunk(
                    content=reply.content,
                    tool_call_chunks=[
                        {"name": tc["name"], "args": json.dumps(tc["args"]), "id": tc["id"], "index": i}
                        for i, tc in enumerate(reply.tool_calls)
                    ] if reply.tool_calls else [],
                ),
                generation_info={"finish_reason": "tool_calls" if reply.tool_calls else "stop"},
            )

    cfg = replace(
        settings,
        chat_workspace_dir=temp_roots[0],
        memory_dir=temp_roots[1],
        chat=replace(settings.chat, max_extract_chars=240),
    )
    monkeypatch.setattr("app.agent.roles.tutor.build_chat_model", lambda _cfg: DocFakeModel(messages=iter([])))
    agent = TutorAgent(cfg=cfg)

    async with make_test_client(agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1]) as client:
        headers = await login(client)
        user_id = (await client.get("/api/v1/profile", headers=headers)).json()["data"]["id"]
        conv = (await client.post("/api/v1/conversations", headers=headers)).json()["data"]["id"]

        async def upload(name: str, raw: bytes) -> dict[str, Any]:
            resp = await client.post(
                "/api/v1/attachments",
                headers=headers,
                data={"conversation_id": conv, "sha256": hashlib.sha256(raw).hexdigest()},
                files={"file": (name, raw)},
            )
            assert resp.status_code == 200
            return resp.json()["data"]

        scanned_pdf = await upload("scan.pdf", _blank_pdf_bytes())
        empty_txt = await upload("empty.txt", b"   \n\t  ")
        full_txt = await upload("short.txt", "短文档完整正文：牛顿第二定律 F=ma。".encode("utf-8"))
        long_txt = await upload("long.txt", ("# 第一节\n算法复杂度与二分查找详细推导。" * 40).encode("utf-8"))

        # 构造一份提取失败文档（保留原件并记录 extract_error）。
        failed_doc = await upload("broken.txt", "原文仍在但模拟上传提取报错".encode("utf-8"))
        async with AsyncSession(test_engine, expire_on_commit=False) as session:
            att_fail = await session.get(Attachment, failed_doc["id"])
            assert att_fail is not None
            att_fail.extracted_path = ""
            att_fail.text_length = 0
            att_fail.extract_error = "文档提取失败（SimulatedError）"
            session.add(att_fail)
            await session.commit()

            # 1) 验证 build_user_message 显式输出五类文档的 content_state（非中文文案推断）
            rows = {
                a.id: a
                for a in (await session.exec(select(Attachment).where(Attachment.conversation_id == conv))).all()
            }
            ws_dir = temp_roots[0] / user_id / conv
            built = await build_user_message(
                [
                    {"type": "text", "text": "算法复杂度"},
                    {"type": "file", "attachment_id": scanned_pdf["id"]},
                    {"type": "file", "attachment_id": failed_doc["id"]},
                    {"type": "file", "attachment_id": empty_txt["id"]},
                    {"type": "file", "attachment_id": full_txt["id"]},
                    {"type": "file", "attachment_id": long_txt["id"]},
                ],
                attachments=rows,
                workspace_dir=ws_dir,
                text_budget=240 * 5,
            )
            states = {
                b["extras"]["attachment_id"]: b["extras"]["content_state"]
                for b in built.content
                if isinstance(b, dict) and "extras" in b
            }
            assert states[scanned_pdf["id"]] == CONTENT_UNAVAILABLE
            assert states[failed_doc["id"]] == CONTENT_UNAVAILABLE
            assert states[empty_txt["id"]] == CONTENT_UNAVAILABLE
            assert states[full_txt["id"]] == CONTENT_FULL
            assert states[long_txt["id"]] == CONTENT_EXCERPT

        # 2) Turn 1：三类不可读文档仅凭状态说明尝试归档 -> 全部被拒绝（0 条记录）
        script.append(AIMessage(content=(
            "试图基于状态说明归档。\n"
            "<attachment_analyses>["
            f"{{\"attachment_ids\":[\"{scanned_pdf['id']}\"],\"focus\":\"扫PDF\",\"result\":\"伪结论1\"}},"
            f"{{\"attachment_ids\":[\"{failed_doc['id']}\"],\"focus\":\"失败文档\",\"result\":\"伪结论2\"}},"
            f"{{\"attachment_ids\":[\"{empty_txt['id']}\"],\"focus\":\"空文档\",\"result\":\"伪结论3\"}}"
            "]</attachment_analyses>"
        )))
        await run_to_end(client, f"/api/v1/conversations/{conv}/runs", headers=headers, json={
            "action": "send",
            "content": [
                {"type": "text", "text": "分析这三个文档"},
                {"type": "file", "attachment_id": scanned_pdf["id"]},
                {"type": "file", "attachment_id": failed_doc["id"]},
                {"type": "file", "attachment_id": empty_txt["id"]},
            ],
        })

        # 3) Turn 2：正常全文与有效检索片段均应允许归档
        script.append(AIMessage(content=(
            "两份可读文档分析完成。\n"
            "<attachment_analyses>["
            f"{{\"attachment_ids\":[\"{full_txt['id']}\"],\"focus\":\"短文档全文\",\"result\":\"全文结论F=ma\"}},"
            f"{{\"attachment_ids\":[\"{long_txt['id']}\"],\"focus\":\"长文档片段\",\"result\":\"片段结论二分查找\"}}"
            "]</attachment_analyses>"
        )))
        await run_to_end(client, f"/api/v1/conversations/{conv}/runs", headers=headers, json={
            "action": "send",
            "content": [
                {"type": "text", "text": "解释二分查找与牛顿定律"},
                {"type": "file", "attachment_id": full_txt["id"]},
                {"type": "file", "attachment_id": long_txt["id"]},
            ],
        })

        # 4) Turn 3：对空文档调用 read_file（返回空文件提醒）和对扫描 PDF 执行失败命令 -> 仍不得归档
        script.extend([
            AIMessage(content="", tool_calls=[
                {"id": "read-empty", "name": "read_file", "args": {"file_path": f"/attachments/{empty_txt['id']}.txt"}},
                {"id": "exec-fail", "name": "execute", "args": {
                    "command": f"{sys.executable} -c 'import sys; sys.exit(1)' /attachments/{scanned_pdf['id']}.pdf",
                }},
            ]),
            AIMessage(content=(
                "仍尝试归档。\n"
                "<attachment_analyses>["
                f"{{\"attachment_ids\":[\"{empty_txt['id']}\"],\"focus\":\"读空文件\",\"result\":\"不应归档\"}},"
                f"{{\"attachment_ids\":[\"{scanned_pdf['id']}\"],\"focus\":\"失败命令\",\"result\":\"不应归档\"}}"
                "]</attachment_analyses>"
            )),
        ])
        await run_to_end(client, f"/api/v1/conversations/{conv}/runs", headers=headers, json={
            "action": "send",
            "content": [{"type": "text", "text": "检查空文件和扫描件"}],
        })

        # 5) Turn 4：后续通过工具确实读取原件内容（execute 成功解析扫描 PDF、read_file 读取提取失败文档原文）-> 允许基于新证据归档
        script.extend([
            AIMessage(content="", tool_calls=[
                {"id": "exec-pdf", "name": "execute", "args": {
                    "command": f"{sys.executable} -c \"import fitz; d=fitz.open('attachments/{scanned_pdf['id']}.pdf'); print('pages=', d.page_count)\"",
                }},
                {"id": "read-broken", "name": "read_file", "args": {"file_path": f"/attachments/{failed_doc['id']}.txt"}},
            ]),
            AIMessage(content=(
                "工具读取后得到真实证据。\n"
                "<attachment_analyses>["
                f"{{\"attachment_ids\":[\"{scanned_pdf['id']}\"],\"focus\":\"工具解析扫描PDF\",\"result\":\"确认共1页空白扫描件\"}},"
                f"{{\"attachment_ids\":[\"{failed_doc['id']}\"],\"focus\":\"工具读回原文\",\"result\":\"已读回原件文本\"}}"
                "]</attachment_analyses>"
            )),
        ])
        await run_to_end(client, f"/api/v1/conversations/{conv}/runs", headers=headers, json={
            "action": "send",
            "content": [{"type": "text", "text": "用工具检查原件"}],
        })

        async with AsyncSession(test_engine, expire_on_commit=False) as session:
            all_msgs = (await session.exec(select(Message).where(Message.conversation_id == conv).order_by(Message.id))).all()
            boundary = (all_msgs[-1].id or 0) + 100

            async def get_analyses(aid: str) -> list[str]:
                res = await attachments_service.query_conversation_attachments(
                    session, user_id=user_id, conversation_id=conv,
                    max_user_message_id=boundary, attachment_id=aid, include_analyses=True,
                )
                return [r.result for r in res.items[0].analyses]

            assert await get_analyses(empty_txt["id"]) == []
            assert await get_analyses(full_txt["id"]) == ["全文结论F=ma"]
            assert await get_analyses(long_txt["id"]) == ["片段结论二分查找"]
            assert await get_analyses(scanned_pdf["id"]) == ["确认共1页空白扫描件"]
            assert await get_analyses(failed_doc["id"]) == ["已读回原件文本"]
