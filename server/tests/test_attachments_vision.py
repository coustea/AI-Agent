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
from langchain_core.exceptions import ModelTimeoutError
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import ToolException
from PIL import Image
from sqlmodel.ext.asyncio.session import AsyncSession

from app.repositories import chat as repo
from app.services import inputs as pipeline_mod
from app.agent import images as image_mod
from app.attachments import storage as att_mod
from app.agent.tools.vision import review
from app.agent.messages import dump_messages
from app.services.chat import ChatService
from app.agent.contracts import ChatPrincipal
from app.config import settings
from app.models import Attachment


def _make_png_bytes() -> bytes:
    """生成最小合法 PNG 图片字节用于测试。"""
    buf = BytesIO()
    img = Image.new("RGB", (64, 32), color=(30, 120, 200))
    img.save(buf, format="PNG")
    return buf.getvalue()


async def test_native_message_keeps_original_text_and_image_paths(
    db_session: AsyncSession, temp_roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """上传即提取文档，本轮消息保留原始文字和图片引用，数据库不存二进制。"""
    from tests.test_chat_api_sse import ScriptAgent
    ws, mem = temp_roots
    agent = ScriptAgent()
    agent.cfg = replace(settings, chat_workspace_dir=ws, memory_dir=mem)
    service = ChatService(agent=agent)
    conv = await repo.create_conversation(db_session, "u")
    doc = await service.upload_attachment(
        db_session, user_id="u", conversation_id=conv.id, filename="notes.md",
        data=b"# notes\nmutex condition", sha256=hashlib.sha256(b"# notes\nmutex condition").hexdigest(),
    )
    raw = _make_png_bytes()
    image = await service.upload_attachment(
        db_session, user_id="u", conversation_id=conv.id, filename="chart.png",
        data=raw, sha256=hashlib.sha256(raw).hexdigest(),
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
        pipeline_mod.DocumentChunk(1, "主题", "a" * 80),
        pipeline_mod.DocumentChunk(2, "主题", "banker target " * 10),
        pipeline_mod.DocumentChunk(3, "主题", "filler" * 100),
        pipeline_mod.DocumentChunk(4, "主题", "alpha" * 5),
    ]
    selected = pipeline_mod.select_chunks(chunks, "banker", budget)
    assert selected and any(chunk.chunk_id == 2 for chunk in selected)
    assert [chunk.chunk_id for chunk in selected] == sorted(chunk.chunk_id for chunk in selected)
    assert len(selected) == 1 or sum(len(chunk.body) + 32 for chunk in selected) <= budget
    assert pipeline_mod.select_chunks([], "banker", budget) == []


async def test_vision_error_keeps_actual_client_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    """视觉调用错误携带客户端读取的全局模型名称及请求时限。"""
    from dataclasses import replace

    from app.config import settings
    from app.logger import error_reason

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
        await review.ainvoke({"image_url": "data:image/png;base64,aW1hZ2U=", "prompt": "分析图片"})
    assert isinstance(raised.value.__cause__, ModelTimeoutError)
    reason = error_reason(raised.value.__cause__)
    assert "视觉模型暂时不可用" in str(raised.value)
    assert "视觉响应读取超时" in reason


@pytest.mark.parametrize("source", ["relative", "absolute", "url", "data"])
async def test_review_accepts_local_files_and_image_urls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str,
) -> None:
    """图片工具可分析会话相对路径、绝对路径、远程 URL 和内联图片。"""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app.agent.messages import TURN_IMAGE_STATE, TurnImageState

    image = tmp_path / "image.png"
    image.write_bytes(_make_png_bytes())
    encoded = image_mod.load_image_data_url(image)
    inputs = {
        "relative": "image.png", "absolute": "/image.png",
        "url": "https://example.com/image.png", "data": encoded,
    }
    invoke = AsyncMock(return_value=AIMessage(content="图片内容"))
    monkeypatch.setattr("app.agent.tools.vision.get_vision_client", Mock(
        return_value=(SimpleNamespace(ainvoke=invoke), asyncio.Semaphore(3)),
    ))
    state = TurnImageState(workspace_dir=tmp_path)
    token = TURN_IMAGE_STATE.set(state)
    try:
        assert await review.ainvoke({"image_url": inputs[source], "prompt": "描述图片"}) == "图片内容"
        content = invoke.call_args.args[0][0].content
        assert content[0] == {"type": "text", "text": "描述图片"}
        assert content[1]["image_url"]["url"] == (inputs[source] if source == "url" else encoded)
    finally:
        TURN_IMAGE_STATE.reset(token)


async def test_turn_image_cache_reuses_encoding_for_each_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同一轮任务内复用原图编码，每次 review 均调用模型，改图后重新编码。"""
    from app.agent import images as att_storage
    from app.agent.messages import TURN_IMAGE_STATE, TurnImageState, encode_model_messages

    ws = tmp_path / "ws"
    ws.mkdir()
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

    state = TurnImageState(workspace_dir=ws)
    token = TURN_IMAGE_STATE.set(state)
    try:
        # 1) 同轮次 encode_model_messages 多次调用只编码一次
        msgs = [HumanMessage(content=[{"type": "text", "text": "分析"}, {
            "type": "image", "url": "/slide.png", "mime_type": "image/png", "extras": {
                "attachment_id": "a1", "filename": "slide.png", "stored": "slide.png",
                "kind": "image", "mime": "image/png", "sha256": sha,
            },
        }])]
        await encode_model_messages(msgs, workspace_root=ws, cfg=settings)
        await encode_model_messages(msgs, workspace_root=ws, cfg=settings)
        assert encode_calls == 1
        with pytest.raises(ValueError, match="SHA-256"):
            att_storage.load_image_data_url(img, sha256="0" * 64, cache=state)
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
        TURN_IMAGE_STATE.reset(token)
        assert not state.encoded


async def test_pure_text_turn_skips_image_encoding_and_vision_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """普通纯文本请求不触发图片编码、能力查询或视觉模型调用。"""
    from app.agent.tutor import TutorAgent
    from app.agent.backend import build_backend
    from app.agent.contracts import RunResult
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

    monkeypatch.setattr("app.agent.tutor.build_chat_model", build_model)
    agent = TutorAgent(cfg=replace(settings, skills_dir=skills))
    result = RunResult()
    async for _ in agent.stream_run([HumanMessage(content='解释牛顿第二定律')], result, principal=principal):
        pass
    assert result.final_message.content == "纯文本回答"
    loader.assert_not_called()


@pytest.mark.parametrize("path", ["../other-user/image.png", "/../other-user/image.png", "/link.png"])
async def test_review_virtual_paths_cannot_read_other_users(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str,
) -> None:
    """视觉工具复用现有工作区路径边界，拒绝穿越及符号链接越界。"""
    from app.agent.messages import TURN_IMAGE_STATE, TurnImageState
    from langchain_core.tools import ToolException
    from app.agent.tools.vision import review
    workspace = tmp_path / "session"
    workspace.mkdir()
    outside = tmp_path / "other-user" / "image.png"
    outside.parent.mkdir()
    outside.write_bytes(_make_png_bytes())
    (workspace / "link.png").symlink_to(outside)
    client = Mock(side_effect=AssertionError("不应发出视觉请求"))
    monkeypatch.setattr("app.agent.tools.vision.get_vision_client", client)
    token = TURN_IMAGE_STATE.set(TurnImageState(workspace_dir=workspace))
    try:
        with pytest.raises(ToolException, match="无法读取"):
            await review.ainvoke({"image_url": path, "prompt": "描述图片"})
    finally:
        TURN_IMAGE_STATE.reset(token)
    client.assert_not_called()
