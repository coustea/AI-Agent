"""原生多模态与 Harness 上下文重构核心回归：能力画像、Blob 媒体、快照保留与能力过滤。"""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from pathlib import Path

import pytest
from langchain.agents.middleware.types import ModelRequest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from deepagents.middleware.unsupported_content import UnsupportedContentMiddleware

from app.agent.harness.context.images import attachment_caption, blob_image_block, persist_image_blob
from app.agent.harness.context.input import AttachmentMeta, build_user_message
from app.agent.harness.context.messages import build_snapshot, snapshot_messages
from app.agent.runtime.backend import build_backend
from app.agent.runtime.contracts import ChatPrincipal
from app.agent.runtime.model import ReasoningChatOpenAI, configure_model_spec
from app.agent.runtime.model_gate import ModelSpec
from tests.token_support import make_runtime


class _ProfileModel(GenericFakeChatModel):
    """支持设置 profile 与 bind_tools 的轻量测试模型。"""

    def bind_tools(self, tools: list[object], **kwargs: object) -> _ProfileModel:
        """原样返回自身以配合 Agent 装配。"""
        return self


def test_model_spec_configures_image_profile() -> None:
    """ModelGate 模型规格决定图片输入能力，并写入客户端画像供框架多模态适配复用。"""
    client = ReasoningChatOpenAI(
        model="demo-model", api_key="test-key", base_url="http://127.0.0.1:1/v1",
        model_source="spec",
    )
    spec = ModelSpec(
        model="demo-model",
        context_window=1000,
        max_output_tokens=100,
        tokenizer="heuristic",
        supports_vision=True,
        supports_tools=True,
        input_budget=850,
    )
    configured = configure_model_spec(client, spec)
    assert configured.profile["image_inputs"] is True
    assert configured.profile["context_window"] == 1000
    text_only = configure_model_spec(client, replace(spec, supports_vision=False))
    assert text_only.profile["image_inputs"] is False


async def test_build_user_message_persists_blob_without_base64(tmp_path: Path) -> None:
    """用户图片在进入图前写入 Blob 并生成稳定说明文本，消息中不包含内联 Base64。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    raw = b"\x89PNG\r\n\x1a\nFAKE"
    (ws / "attachments").mkdir()
    (ws / "attachments" / "a.png").write_bytes(raw)
    principal = ChatPrincipal("u", "c", ws, tmp_path / "memory")
    skills = tmp_path / "skills"
    skills.mkdir()
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2, role="tutor")
    meta = AttachmentMeta(
        attachment_id="att-1", filename="a.png", kind="image", mime="image/png",
        stored="attachments/a.png", sha256=hashlib.sha256(raw).hexdigest(),
    )
    msg = await build_user_message(
        [{"type": "text", "text": "看图"}, {"type": "image", "attachment_id": "att-1"}],
        attachments={"att-1": meta}, workspace_dir=ws, text_budget=4000, backend=backend,
    )
    assert msg.content[0]["text"] == "看图"
    assert "att-1" in msg.content[1]["text"] and "/attachments/a.png" in msg.content[1]["text"]
    image = msg.content[2]
    assert image["type"] == "image" and image["deepagents_blob"]
    assert "base64" not in json.dumps(msg.content)
    blob = ws / "blobs" / image["deepagents_blob"]
    assert blob.read_bytes() == raw
    assert msg.additional_kwargs["message_source"] == "user"


async def test_snapshot_retention_is_model_independent_and_idempotent(tmp_path: Path) -> None:
    """快照保留当前用户图片与最近 N 张历史用户图片，工具图片折叠为引用且重复执行幂等。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    principal = ChatPrincipal("u", "c", ws, tmp_path / "memory")
    skills = tmp_path / "skills"
    skills.mkdir()
    backend = build_backend(principal, skills_dir=skills, shell_timeout=2, role="tutor")
    digests = {}
    for idx in range(3):
        raw = f"img-{idx}".encode()
        digest = await persist_image_blob(backend, raw, "image/png")
        digests[idx] = digest
    def user_image(idx: int, msg_id: str) -> HumanMessage:
        ref = {"attachment_id": f"att-{idx}", "filename": f"{idx}.png", "kind": "image", "mime": "image/png", "stored": f"attachments/{idx}.png"}
        return HumanMessage(id=msg_id, content=[{"type": "text", "text": f"问题{idx}"}, blob_image_block(ref, digests[idx])], additional_kwargs={"message_source": "user"})
    tool_img = ToolMessage(content=[{"type": "image", "mime_type": "image/png", "deepagents_blob": digests[0], "extras": {"stored": "attachments/0.png", "filename": "0.png", "kind": "image", "mime": "image/png"}}], tool_call_id="t1", name="read_file")
    messages = [
        user_image(0, "u0"), AIMessage(content="回答0"),
        user_image(1, "u1"), AIMessage(content="回答1"),
        tool_img,
        user_image(2, "u2"),
    ]
    snap = snapshot_messages(messages, keep_images=1)
    assert snap[0].content[1]["type"] == "text"  # 更早历史图折叠
    assert snap[2].content[1]["type"] == "image"  # 最近 1 张历史图保留
    assert snap[4].content[0]["type"] == "text"  # 工具图片折叠为引用
    assert snap[5].content[1]["type"] == "image"  # 当前真实用户图片保留
    assert "base64" not in json.dumps([m.content for m in snap], ensure_ascii=False)
    assert snapshot_messages(snap, keep_images=1)[0].content == snap[0].content
    assert snapshot_messages(snap, keep_images=1)[5].content == snap[5].content


async def test_unsupported_content_filters_image_but_keeps_attachment_caption(tmp_path: Path) -> None:
    """纯文本模型请求中不发送图片块，但稳定附件说明仍保留供 review 使用。"""
    caption = attachment_caption(
        {"attachment_id": "att-1", "filename": "a.png", "stored": "attachments/a.png"}, index=1,
    )
    msg = HumanMessage(content=[
        {"type": "text", "text": "看图"},
        {"type": "text", "text": caption},
        {"type": "image", "mime_type": "image/png", "base64": "aGVsbG8=", "extras": {"attachment_id": "att-1", "stored": "attachments/a.png"}},
    ])
    text_model = _ProfileModel(messages=iter([]))
    text_model.profile = {"image_inputs": False}
    captured = {}
    async def handler(request: ModelRequest) -> None:
        captured["messages"] = request.messages
        return None
    await UnsupportedContentMiddleware().awrap_model_call(ModelRequest(model=text_model, messages=[msg], tools=[]), handler)
    blocks = captured["messages"][0].content
    assert all(block["type"] != "image" for block in blocks)
    assert any("att-1" in (block.get("text") or "") for block in blocks)


async def test_snapshot_estimation_respects_image_capability() -> None:
    """快照估值由 ModelGate 模型规格决定：纯文本模型不计保留图片的视觉成本。"""
    block = blob_image_block(
        {"stored": "attachments/a.png", "filename": "a.png", "kind": "image", "mime": "image/png"},
        "a" * 64,
    )
    msg = HumanMessage(content=[{"type": "text", "text": "看图"}, block])
    multimodal = await build_snapshot(
        [msg], keep_images=2, runtime=make_runtime(supports_vision=True),
    )
    text_only = await build_snapshot(
        [msg], keep_images=2, runtime=make_runtime(supports_vision=False),
    )
    assert multimodal.tokens == text_only.tokens + 1024
