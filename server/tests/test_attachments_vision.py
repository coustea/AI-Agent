"""无工具附件预处理管道测试：延迟视觉解析、多轮复用、AI 关键词规划检索与工具清理校验。"""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from docx import Document as DocxDocument
from langchain_core.exceptions import ModelTimeoutError
from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableLambda
from PIL import Image
from pydantic import ValidationError
from sqlmodel.ext.asyncio.session import AsyncSession

from app.chat import repo
from app.chat.attachments import pipeline as pipeline_mod
from app.chat.attachments import storage as att_mod
from app.chat.attachments.vision import VisionClient
from app.chat.context import prepare_turn
from app.chat.messages import dump_messages, load_messages
from app.chat.service import ChatService
from app.chat.workspace import ChatPrincipal
from app.config import VisionSettings, settings
from app.models import Attachment


@pytest.mark.parametrize("payload", [
    {"keywords": "循环等待", "chunk_ids": []},
    {"keywords": [], "chunk_ids": 2},
    {"keywords": None, "chunk_ids": []},
    {"keywords": [], "chunk_ids": [True, "2", 2.5]},
])
def test_search_plan_rejects_invalid_json_types(payload: dict[str, Any]) -> None:
    """外部规划输出不能将字符串拆成字符，或将布尔、小数强转为片段编号。"""
    with pytest.raises(ValidationError):
        pipeline_mod.SearchPlan.model_validate(payload)


def test_search_plan_keeps_valid_unique_terms_and_chunk_ids() -> None:
    """类型化规划去掉空关键词与重复术语，不强转错误编号。"""
    plan = pipeline_mod.SearchPlan.model_validate(
        {"keywords": [" 银行家算法 ", "银行家算法", ""], "chunk_ids": [2]},
    )
    assert plan.keywords == ("银行家算法",) and plan.chunk_ids == (2,)


async def upload_attachment(
    session: AsyncSession,
    *,
    user_id: str,
    conversation_id: str,
    filename: str,
    data: bytes,
    workspace_root: Path,
) -> Attachment:
    """经真实上传服务准备附件，测试不调用模型或真实数据库。"""
    service = ChatService(agent=None, workspace_root=workspace_root)
    response = await service.upload_attachment(
        session,
        user_id=user_id,
        conversation_id=conversation_id,
        filename=filename,
        data=data,
        sha256=hashlib.sha256(data).hexdigest(),
    )
    return await session.get(Attachment, response.id)


def _make_png_bytes() -> bytes:
    """生成最小合法 PNG 图片字节用于测试。"""
    buf = BytesIO()
    img = Image.new("RGB", (64, 32), color=(30, 120, 200))
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_docx_bytes(heading: str, text: str) -> bytes:
    """生成含标题与正文的最小合法 DOCX 字节用于测试。"""
    doc = DocxDocument()
    doc.add_heading(heading, level=1)
    doc.add_paragraph(text)
    buf = BytesIO()
    doc.save(buf)
    return buf.getvalue()


class _FakeVision(VisionClient):
    """不发外网请求的模拟视觉客户端，记录调用次数与收到的用户问题。"""

    def __init__(self) -> None:
        """初始化模拟视觉客户端。"""
        self._model = object()  # type: ignore[assignment]
        self.calls: list[str] = []

    async def analyze_image(self, data: bytes, mime: str, filename: str) -> str:
        """结合用户问题返回结构化模拟解析结果。"""
        self.calls.append(filename)
        return f"### 图片完整信息\n图中显示 {filename} ({mime}, {len(data)}B)\n### 针对用户问题的关键观察\n定位到第 2 行空指针异常。"


class _FakePlannerModel:
    """模拟 Stage 1 AI 检索规划模型：返回文档真实术语关键词与章节编号。"""

    def __init__(self, payload: str | None = None, *, fail: bool = False) -> None:
        """初始化模拟规划输出或异常模式。"""
        self._payload = payload or ""
        self._fail = fail
        self.prompts: list[str] = []

    def with_structured_output(self, schema: Any, *, method: str) -> RunnableLambda:
        """验证生产路径明确选择工具调用结构化输出。"""
        assert schema is pipeline_mod.SearchPlan and method == "function_calling"
        return RunnableLambda(self.ainvoke)

    async def ainvoke(self, messages: list[Any], **kwargs: Any) -> pipeline_mod.SearchPlan:
        """记录提示词并返回经过真实 Schema 校验的规划。"""
        self.prompts.append(str(messages[-1].content))
        if self._fail:
            raise ModelTimeoutError("planner timeout")
        return pipeline_mod.SearchPlan.model_validate_json(self._payload)


async def test_planner_rejects_ids_outside_actual_input_map(monkeypatch: pytest.MonkeyPatch) -> None:
    """即使编号属于文档总范围，也不能引用本次地图中没有的片段。"""
    model = _FakePlannerModel('{"keywords": ["模型关键词"], "chunk_ids": [2]}')
    monkeypatch.setattr(pipeline_mod, "build_chat_model", Mock(return_value=model))
    plan = await pipeline_mod.plan_document_search(
        settings, filename="sample.md", question="local", doc_map="[C1] 开始\n[C3] 结束",
        chunk_count=3,
    )
    assert plan.keywords == ("local",) and plan.chunk_ids == (1, 3)


@pytest.mark.parametrize("failed", [False, True])
async def test_planner_unavailable_uses_local_keywords(
    monkeypatch: pytest.MonkeyPatch, failed: bool,
) -> None:
    """规划模型未配置或加载失败时仍按本地关键词完成检索规划。"""
    loader = Mock(return_value=None, side_effect=RuntimeError("无法加载模型") if failed else None)
    monkeypatch.setattr(pipeline_mod, "build_chat_model", loader)
    plan = await pipeline_mod.plan_document_search(
        settings, filename="笔记.md", question="local", doc_map="[C1] 概述", chunk_count=1,
    )
    assert plan.keywords == ("local",) and plan.chunk_ids == (1,)
    loader.assert_called_once_with(settings)


@pytest.mark.parametrize("mode", ["native", "cached"])
async def test_image_bypass_does_not_load_auxiliary_models(
    db_session: AsyncSession, temp_roots: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    """原生图片输入和描述缓存命中均不加载视觉或规划客户端。"""
    ws, mem = temp_roots
    conv = await repo.create_conversation(db_session, "u")
    attachment = await upload_attachment(
        db_session, user_id="u", conversation_id=conv.id, filename="图片.png",
        data=_make_png_bytes(), workspace_root=ws,
    )
    if mode == "cached":
        attachment.text = pipeline_mod._IMAGE_DESCRIPTION_PREFIX + "已缓存图片描述"
    cfg = replace(settings, agent=replace(settings.agent, llm=replace(
        settings.agent.llm, input_modalities=("text", "image") if mode == "native" else ("text",),
    )))
    loader = Mock(side_effect=AssertionError("不应加载辅助模型"))
    monkeypatch.setattr(pipeline_mod, "get_vision_client", loader)
    monkeypatch.setattr(pipeline_mod, "build_chat_model", loader)
    block, update = await pipeline_mod._prepare_attachment(
        attachment, principal=ChatPrincipal("u", conv.id, ws / "u" / conv.id, mem / "u"),
        question="描述图片", cfg=cfg, text_budget=4000,
    )
    assert block.status == "available" and update is None
    assert block.image_input is (mode == "native")
    if mode == "cached":
        assert block.body == "已缓存图片描述"
    loader.assert_not_called()


@pytest.mark.parametrize(
    ("budget", "expected_ids"),
    [(0, [2]), (170, [2]), (200, [2]), (250, [2, 4]), (400, [1, 2, 4]), (2000, [1, 2, 3, 4])],
)
def test_document_selection_preserves_ranking_and_budget(
    budget: int, expected_ids: list[int]
) -> None:
    """优先片段必保留，后续按预算跳过长片段，返回时恢复原文顺序。"""
    chunks = [
        pipeline_mod.DocumentChunk(1, "主题", "a" * 80),
        pipeline_mod.DocumentChunk(2, "主题", "banker target " * 10),
        pipeline_mod.DocumentChunk(3, "主题", "filler" * 100),
        pipeline_mod.DocumentChunk(4, "主题", "alpha" * 5),
    ]
    selected = pipeline_mod.select_chunks(
        chunks,
        pipeline_mod.SearchPlan(keywords=("banker",), chunk_ids=(2,)),
        budget_chars=budget,
    )
    assert [chunk.chunk_id for chunk in selected] == expected_ids
    assert len(selected) == 1 or sum(len(chunk.body) + 32 for chunk in selected) <= budget
    assert (
        pipeline_mod.select_chunks([], pipeline_mod.SearchPlan(keywords=(), chunk_ids=()), budget_chars=budget) == []
    )


@pytest.mark.asyncio
async def test_turn_driven_vision_and_multi_turn_history_without_tools(
    db_session: AsyncSession,
    temp_roots: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证图片上传不调视觉模型，发送消息时按问题解析并回写，二轮追问自动复用且零附件工具。"""
    ws, mem = temp_roots
    conv = await repo.create_conversation(db_session, "u1", "无工具附件测试")
    fake_vision = _FakeVision()
    loader = Mock(return_value=fake_vision)
    monkeypatch.setattr(pipeline_mod, "get_vision_client", loader)

    # 上传 DOCX（保留标题）与 PNG（仅落盘与读尺寸，不调视觉模型）。
    docx_att = await upload_attachment(
        db_session,
        user_id="u1",
        conversation_id=conv.id,
        filename="hw.docx",
        data=_make_docx_bytes("第一章 并发基础", "互斥锁与条件变量"),
        workspace_root=ws,
    )
    assert docx_att.kind == att_mod.KIND_DOCX
    assert docx_att.text == ""
    from app.config import settings
    text_only_cfg = replace(
        settings,
        agent=replace(
            settings.agent,
            llm=replace(settings.agent.llm, input_modalities=("text",)),
        ),
    )
    parsed = await prepare_turn(
        db_session,
        principal=ChatPrincipal(
            conv.user_id, conv.id, ws / conv.user_id / conv.id, mem / conv.user_id
        ),
        history=[],
        question="解析文档",
        attachments=[docx_att],
        cfg=text_only_cfg,
    )
    assert (
        "# 第一章 并发基础" in str(parsed.messages[-1].content)
        and "互斥锁与条件变量" in docx_att.text
    )

    img_att = await upload_attachment(
        db_session,
        user_id="u1",
        conversation_id=conv.id,
        filename="err.png",
        data=_make_png_bytes(),
        workspace_root=ws,
    )
    assert img_att.kind == att_mod.KIND_IMAGE
    assert img_att.width == 64 and img_att.height == 32
    assert img_att.text == ""
    assert fake_vision.calls == []
    loader.assert_not_called()

    # 3. 首轮提问触发问题驱动视觉解析并写回 DB
    turn1 = await prepare_turn(
        db_session,
        principal=ChatPrincipal(
            conv.user_id, conv.id, ws / conv.user_id / conv.id, mem / conv.user_id
        ),
        history=[],
        question="这个报错截图第 2 行怎么修？",
        attachments=[img_att],
        cfg=text_only_cfg,
    )
    assert len(fake_vision.calls) == 1
    assert fake_vision.calls[0] == "err.png"
    turn1_text = str(turn1.messages[-1].content)
    assert "第 2 行空指针异常" in turn1_text
    assert "inspect_image" not in turn1_text

    # 落库首轮消息，模拟二轮追问（不再重复调用视觉模型）
    await repo.save_user_turn(
        db_session,
        conv,
        content="这个报错截图第 2 行怎么修？",
        attachment_ids=[img_att.id],
    )
    row = repo.Message(role=repo.ROLE_ASSISTANT, content="请先判空再解引用。")
    row.conversation_id = conv.id
    db_session.add(row)
    await db_session.flush()

    turn2 = await prepare_turn(
        db_session,
        principal=turn1.principal,
        history=load_messages(
            dump_messages([*turn1.messages, AIMessage(content="请先判空再解引用。")])
        ),
        question="能给一段修复后的代码示例吗？",
        attachments=[],
        cfg=text_only_cfg,
    )
    assert len(fake_vision.calls) == 1
    loader.assert_called_once_with(text_only_cfg.agent.vision)
    history_contents = "\n".join(str(m.content) for m in turn2.messages[:-1])
    assert "<attachment" in history_contents
    assert "第 2 行空指针异常" in history_contents


@pytest.mark.asyncio
async def test_long_doc_ai_keyword_planning_and_fallback(
    db_session: AsyncSession,
    temp_roots: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证超长文档不被硬拒，由 AI 规划器决定关键词与章节后精准召回，且规划异常时平滑兜底。"""
    from app.config import settings
    ws, mem = temp_roots
    cfg = replace(settings, chat=replace(settings.chat, max_extract_chars=4000))
    conv = await repo.create_conversation(db_session, "u2", "长文档检索测试")

    filler = "这是操作系统基础背景铺垫段落用于填充上下文长度。" * 90
    long_md = "\n\n".join(
        [
            f"# 第 1 章 进程概述\n{filler}",
            f"# 第 2 章 内存分页\n{filler}",
            f"# 第 3 章 死锁与银行家算法\n当多个线程形成循环等待且同时满足互斥、占有且等待、不可剥夺四个条件时触发死锁。银行家算法通过安全性检查寻找安全序列避免系统进入不安全状态。\n{filler[:600]}",
            f"# 第 4 章 文件系统索引节点\n{filler}",
        ]
    )

    doc_att = await upload_attachment(
        db_session,
        user_id="u2",
        conversation_id=conv.id,
        filename="os_notes.md",
        data=long_md.encode("utf-8"),
        workspace_root=ws,
    )
    assert doc_att.text == ""

    planner = _FakePlannerModel(
        '{"keywords": ["银行家算法", "循环等待", "安全序列"], "chunk_ids": [3]}'
    )
    monkeypatch.setattr(pipeline_mod, "build_chat_model", Mock(return_value=planner))
    prepared = await prepare_turn(
        db_session,
        principal=ChatPrincipal(
            conv.user_id, conv.id, ws / conv.user_id / conv.id, mem / conv.user_id
        ),
        history=[],
        question="第三部分里提到的卡死现象是怎么避免的？",
        attachments=[doc_att],
        cfg=cfg,
    )
    assert len(planner.prompts) == 1
    assert "第 3 章 死锁与银行家算法" in planner.prompts[0]

    injected = str(prepared.messages[-1].content)
    assert ".extracted.md" in injected and filler not in injected
    assert "银行家算法通过安全性检查寻找安全序列" in injected

    # 验证规划器超时/失败时的兜底路径不会中断对话
    failed_planner = _FakePlannerModel(fail=True)
    monkeypatch.setattr(pipeline_mod, "build_chat_model", Mock(return_value=failed_planner))
    fallback_turn = await prepare_turn(
        db_session,
        principal=ChatPrincipal(
            conv.user_id, conv.id, ws / conv.user_id / conv.id, mem / conv.user_id
        ),
        history=[],
        question="帮我概览这份文档",
        attachments=[doc_att],
        cfg=cfg,
    )
    fallback_text = str(fallback_turn.messages[-1].content)
    assert len(failed_planner.prompts) == cfg.agent.execution.model_retries + 1
    assert "相关章节" in fallback_text and "第 1 章 进程概述" in fallback_text
    original = att_mod.get_attachment_path(doc_att, ws)
    assert original.read_text() == long_md
    indexed = original.with_name(original.name + ".extracted.md").read_text()
    assert "[C1]" in indexed and "银行家算法通过安全性检查" in indexed


async def test_vision_error_keeps_actual_client_configuration() -> None:
    """视觉调用错误携带实际注入配置，不误报全局默认时限。"""
    from dataclasses import replace

    from app.chat.attachments.vision import VisionClient
    from app.config import settings
    from app.logger import error_reason

    class FailedVision:
        """替代真实网络客户端。"""

        async def ainvoke(self, messages: Any) -> Any:
            """模拟上游请求超时。"""
            raise ModelTimeoutError("视觉响应读取超时")

    client = VisionClient(replace(settings.agent.vision, model="isolated-vision", timeout=0.3))
    client._model = FailedVision()
    with pytest.raises(ModelTimeoutError) as raised:
        await client.analyze_image(b"image", "image/png", "测试.png")
    reason = error_reason(raised.value)
    assert "isolated-vision" in reason and "0.3 秒" in reason
    assert "视觉响应读取超时" in reason and "测试.png" in reason


@pytest.mark.parametrize(
    ("case", "status", "explanation"),
    [
        ("missing", "original_missing", "附件原件不存在或不可读取"),
        ("no_vision", "vision_unavailable", "视觉模型未配置"),
        ("empty_vision", "extraction_failed", "图片视觉解析失败"),
        ("failed_vision", "extraction_failed", "图片视觉解析失败"),
        ("broken_doc", "extraction_failed", "文档文本提取失败"),
        ("empty_doc", "empty", "文档没有可提取的文本"),
    ],
)
async def test_attachment_explanations_and_cache_writeback(
    db_session: AsyncSession,
    temp_roots: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    status: str,
    explanation: str,
) -> None:
    """附件块直接传入提示词，异常说明保留，缓存只在主协程回写。"""
    ws, mem = temp_roots
    conv = await repo.create_conversation(db_session, "u")
    filename, data = "image.png", _make_png_bytes()
    if case == "broken_doc":
        filename, data = "broken.docx", _make_docx_bytes("标题", "正文")
    elif case == "empty_doc":
        filename, data = "empty.md", b"  \n"
    att = await upload_attachment(
        db_session,
        user_id="u",
        conversation_id=conv.id,
        filename=filename,
        data=data,
        workspace_root=ws,
    )
    if case == "broken_doc":
        att_mod.get_attachment_path(att, ws).write_bytes(b"invalid zip")
    if case == "missing":
        att_mod.get_attachment_path(att, ws).unlink()

    class Vision(_FakeVision):
        """返回空分析或明确可恢复异常，不发起真实模型请求。"""

        async def analyze_image(self, data: bytes, mime: str, filename: str) -> str:
            """验证并发准备阶段未提前修改缓存。"""
            assert att.text == att.extract_error == ""
            if case == "failed_vision":
                raise ModelTimeoutError("isolated vision timeout")
            return ""

    from app.config import settings
    text_only_cfg = replace(
        settings,
        agent=replace(
            settings.agent,
            llm=replace(settings.agent.llm, input_modalities=("text",)),
            vision=VisionSettings() if case == "no_vision" else settings.agent.vision,
        ),
    )
    principal = ChatPrincipal("u", conv.id, ws / "u" / conv.id, mem / "u")
    vision = Vision() if case in {"empty_vision", "failed_vision"} else None
    monkeypatch.setattr(pipeline_mod, "get_vision_client", Mock(return_value=vision))
    item, update = await pipeline_mod._prepare_attachment(
        att,
        principal=principal,
        question="分析附件",
        cfg=text_only_cfg,
        text_budget=4000,
    )
    assert att.text == att.extract_error == ""
    assert item.status == status and explanation in item.body
    assert item.filename == filename and item.path == str(att_mod.get_attachment_path(att, ws))
    prepared = await prepare_turn(
        db_session,
        principal=principal,
        history=[],
        question="分析附件",
        attachments=[att],
        cfg=text_only_cfg,
    )
    prompt = str(prepared.messages[-1].content)
    assert f'status="{status}"' in prompt and explanation in prompt
    if update is not None:
        assert (att.text, att.extract_error) == update
        await db_session.refresh(att)
        assert (att.text, att.extract_error) == update
