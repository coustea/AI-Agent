"""多轮历史附件重建：最新轮展开标准图片块/文档正文，历史轮只保留引用。"""

from __future__ import annotations

import base64
from pathlib import Path

from langchain_core.messages import HumanMessage

from app.repositories.chat import RunExecution, StoredMessage
from app.services.chat import build_user_message
from app.services.runs import load_llm_history
from app.storage.files import AttachmentMeta


async def test_current_image_uses_standard_block_and_history_reference(tmp_path: Path) -> None:
    """当前轮图片读取原件构造标准 LangChain 图片块；历史轮不再携带 Base64。"""
    workspace = tmp_path / "ws"
    stored = workspace / "attachments/a.png"
    stored.parent.mkdir(parents=True)
    raw = b"\x89PNG\r\n\x1a\nimage-bytes"
    stored.write_bytes(raw)
    meta = AttachmentMeta(
        attachment_id="a", filename="a.png", kind="image", mime="image/png",
        stored="attachments/a.png", sha256="x", extracted_path=None,
        text_length=0, extract_error="",
    )
    content = [{"type": "text", "text": "看图"}, {"type": "file", "attachment_id": "a"}]
    latest = await build_user_message(
        content,
        attachments={"a": meta},
        workspace_dir=workspace,
        text_budget=2000,
        expand_attachments=True,
    )
    image_blocks = [block for block in latest.content_blocks if block["type"] == "image"]
    assert len(image_blocks) == 1
    assert image_blocks[0]["mime_type"] == "image/png"
    assert image_blocks[0]["base64"] == base64.b64encode(raw).decode("ascii")
    assert "a.png" in str(latest.text)

    historical = await build_user_message(
        content,
        attachments={"a": meta},
        workspace_dir=workspace,
        text_budget=2000,
        expand_attachments=False,
    )
    assert all(block["type"] != "image" for block in historical.content_blocks)
    assert "/attachments/a.png" in str(historical.text)


async def test_only_latest_turn_inlines_attachment_text(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    stored = workspace / "attachments/a.txt"
    extracted = workspace / "attachments/a.extracted.md"
    stored.parent.mkdir(parents=True)
    stored.write_text("ORIGINAL", encoding="utf-8")
    extracted.write_text("UNIQUE_ATTACHMENT_BODY", encoding="utf-8")
    attachment = AttachmentMeta(
        attachment_id="a", filename="a.txt", kind="text", mime="text/plain",
        stored="attachments/a.txt", sha256="x", extracted_path="attachments/a.extracted.md",
        text_length=22, extract_error="",
    )
    ref = ({"block_index": 1, "text_offset": 0, "attachment_id": "a"},)
    messages = (
        StoredMessage(
            id=1, role="user", content="第一轮", attachments=ref, tool_calls=(),
            tool_call_id="", tool_name="", status="completed",
        ),
        StoredMessage(
            id=2, role="assistant", content="旧回答", attachments=(), tool_calls=(),
            tool_call_id="", tool_name="", status="completed",
        ),
        StoredMessage(
            id=3, role="user", content="最新一轮", attachments=ref, tool_calls=(),
            tool_call_id="", tool_name="", status="completed",
        ),
    )
    execution = RunExecution(
        run_id="r2", user_id="u", conversation_id="c", action="send",
        created_at=None, messages=messages,
        attachments={"a": attachment}, latest_user_message_id=3,
    )
    history = await load_llm_history(execution, workspace_dir=workspace, text_budget=2000)
    humans = [message for message in history if isinstance(message, HumanMessage)]
    assert len(humans) == 2
    assert "UNIQUE_ATTACHMENT_BODY" not in str(humans[0].text)
    assert "UNIQUE_ATTACHMENT_BODY" in str(humans[1].text)
    assert "/attachments/a.txt" in str(humans[0].text)
