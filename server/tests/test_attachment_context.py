"""多轮历史附件重建：多模态模型直读图片块，文本模型输出 review 指引。"""

from __future__ import annotations

import base64
from pathlib import Path

from langchain_core.messages import HumanMessage, ToolMessage

from app.agent.execution.history import build_history
from app.chat_records import AttachmentRecord, MessageHistory, MessageRow


def _image_record(attachment_id: str = "a") -> AttachmentRecord:
    """构造图片附件只读记录。"""
    return AttachmentRecord(
        id=attachment_id, filename="a.png", kind="image", mime="image/png", size=0,
        stored="attachments/a.png",
    )


async def test_current_image_uses_standard_block_and_history_reference(tmp_path: Path) -> None:
    """当前轮图片读取原件构造标准 LangChain 图片块；历史轮不再携带 Base64。"""
    workspace = tmp_path / "ws"
    stored = workspace / "attachments/a.png"
    stored.parent.mkdir(parents=True)
    raw = b"\x89PNG\r\n\x1a\nimage-bytes"
    stored.write_bytes(raw)
    record = _image_record()
    row = MessageRow(
        id=1, turn_id=1, role="user",
        content_blocks=(
            {"type": "text", "text": "看图"},
            {"type": "image", "attachment_id": "a"},
        ),
    )
    latest_history = MessageHistory(messages=(row,), attachments={"a": record}, turn_id=1)
    latest = (await build_history(
        latest_history, workspace_dir=workspace, text_budget=2000, vision=True,
    ))[0]
    assert isinstance(latest, HumanMessage)
    image_blocks = [block for block in latest.content_blocks if block["type"] == "image"]
    assert len(image_blocks) == 1
    assert image_blocks[0]["mime_type"] == "image/png"
    assert image_blocks[0]["base64"] == base64.b64encode(raw).decode("ascii")
    assert "a.png" in str(latest.text)

    historical_history = MessageHistory(messages=(row,), attachments={"a": record}, turn_id=2)
    historical = (await build_history(
        historical_history, workspace_dir=workspace, text_budget=2000, vision=True,
    ))[0]
    assert all(block["type"] != "image" for block in historical.content_blocks)
    assert "attachments/a.png" in str(historical.text) and "/attachments/a.png" not in str(historical.text)


async def test_only_latest_turn_inlines_attachment_text(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    stored = workspace / "attachments/a.txt"
    extracted = workspace / "attachments/a.extracted.md"
    stored.parent.mkdir(parents=True)
    stored.write_text("ORIGINAL", encoding="utf-8")
    extracted.write_text("UNIQUE_ATTACHMENT_BODY", encoding="utf-8")
    attachment = AttachmentRecord(
        id="a", filename="a.txt", kind="text", mime="text/plain", size=0,
        stored="attachments/a.txt", extracted_path="attachments/a.extracted.md",
        text_length=22,
    )
    user_blocks = ({"type": "file", "attachment_id": "a"},)
    history_data = MessageHistory(
        messages=(
            MessageRow(id=1, turn_id=1, role="user", content_blocks=({"type": "text", "text": "第一轮"}, *user_blocks)),
            MessageRow(id=2, turn_id=1, role="assistant", content_blocks=({"type": "text", "text": "旧回答"},)),
            MessageRow(id=3, turn_id=2, role="user", content_blocks=({"type": "text", "text": "最新一轮"}, *user_blocks)),
        ),
        attachments={"a": attachment},
        turn_id=2,
    )
    history = await build_history(history_data, workspace_dir=workspace, text_budget=2000, vision=True)
    humans = [message for message in history if isinstance(message, HumanMessage)]
    assert len(humans) == 2
    assert "UNIQUE_ATTACHMENT_BODY" not in str(humans[0].text)
    assert "UNIQUE_ATTACHMENT_BODY" in str(humans[1].text)
    assert "attachments/a.txt" in str(humans[0].text)


async def test_text_builder_outputs_review_guidance_without_image_blocks(tmp_path: Path) -> None:
    """文本模型构建纯文本消息：图片只输出路径与 review 指引，绝不携带图片块。"""
    workspace = tmp_path / "ws"
    stored = workspace / "attachments/a.png"
    stored.parent.mkdir(parents=True)
    stored.write_bytes(b"\x89PNG\r\n\x1a\nimage-bytes")
    record = _image_record()
    row = MessageRow(
        id=1, turn_id=1, role="user",
        content_blocks=(
            {"type": "text", "text": "看图"},
            {"type": "image", "attachment_id": "a"},
        ),
    )
    latest = (await build_history(
        MessageHistory(messages=(row,), attachments={"a": record}, turn_id=1),
        workspace_dir=workspace, text_budget=2000, vision=False,
    ))[0]
    assert all(block["type"] != "image" for block in latest.content_blocks)
    text = str(latest.text)
    assert 'review(url="attachments/a.png"' in text
    assert "attachments/a.png" in text

    historical = (await build_history(
        MessageHistory(messages=(row,), attachments={"a": record}, turn_id=2),
        workspace_dir=workspace, text_budget=2000, vision=False,
    ))[0]
    assert all(block["type"] != "image" for block in historical.content_blocks)
    assert "历史附件" in str(historical.text)
    assert "review(url=" in str(historical.text)


async def test_history_builder_selects_text_builder_for_text_model(tmp_path: Path) -> None:
    """build_history 依据 vision=False 不输出图片块，形状与纯文本模型一致。"""
    workspace = tmp_path / "ws"
    stored = workspace / "attachments/a.png"
    stored.parent.mkdir(parents=True)
    stored.write_bytes(b"\x89PNG\r\n\x1a\nimage-bytes")
    record = _image_record()
    row = MessageRow(
        id=1, turn_id=1, role="user",
        content_blocks=({"type": "text", "text": "看图"}, {"type": "image", "attachment_id": "a"}),
    )
    history = await build_history(
        MessageHistory(messages=(row,), attachments={"a": record}, turn_id=1),
        workspace_dir=workspace, text_budget=2000, vision=False,
    )
    human = history[0]
    assert isinstance(human, HumanMessage)
    assert all(block["type"] != "image" for block in human.content_blocks)
    assert 'review(url="attachments/a.png"' in str(human.text)


async def test_historical_tool_results_are_clipped_without_breaking_pairing(tmp_path: Path) -> None:
    """历史轮工具结果保留首尾摘要，当前轮保持完整且工具调用配对不被拆散。"""
    long_result = "头" * 900 + "尾" * 400
    history = MessageHistory(
        messages=(
            MessageRow(id=1, turn_id=1, role="user", content_blocks=({"type": "text", "text": "旧问题"},)),
            MessageRow(
                id=2, turn_id=1, role="assistant", content_blocks=(),
                tool_calls=({"id": "call-old", "name": "read_file", "args": {"file_path": "/a"}},),
            ),
            MessageRow(
                id=3, turn_id=1, role="tool",
                content_blocks=({"type": "text", "text": long_result},),
                tool_call_id="call-old", tool_name="read_file",
            ),
            MessageRow(id=4, turn_id=2, role="user", content_blocks=({"type": "text", "text": "当前问题"},)),
            MessageRow(
                id=5, turn_id=2, role="assistant", content_blocks=(),
                tool_calls=({"id": "call-new", "name": "read_file", "args": {"file_path": "/b"}},),
            ),
            MessageRow(
                id=6, turn_id=2, role="tool",
                content_blocks=({"type": "text", "text": long_result},),
                tool_call_id="call-new", tool_name="read_file",
            ),
        ),
        attachments={},
        turn_id=2,
    )
    messages = await build_history(
        history, workspace_dir=tmp_path, text_budget=2000, vision=True,
    )
    tools = [message for message in messages if isinstance(message, ToolMessage)]
    assert len(tools) == 2
    historical_text = str(tools[0].text)
    assert "历史轮工具结果已省略" in historical_text
    assert historical_text.startswith("头" * 800)
    assert historical_text.endswith("尾" * 200)
    assert str(tools[1].text) == long_result
