"""聊天提交 DTO：拒绝空内容、纯空白文本与空白附件引用。"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.schemas.chat import AttachmentContent, SendRunReq, TextContent


@pytest.mark.parametrize(
    "content",
    [
        [],
        [TextContent(type="text", text="")],
        [TextContent(type="text", text="   \n\t")],
    ],
)
def test_send_run_rejects_blank_content(content: list[object]) -> None:
    """没有任何有效文本或附件引用的提交必须被拒绝。"""
    with pytest.raises(ValidationError):
        SendRunReq(action="send", reasoning="off", content=content)  # type: ignore[arg-type]


@pytest.mark.parametrize("value", ["", "   ", "x" * 65])
def test_attachment_content_rejects_invalid_id(value: str) -> None:
    """附件引用必须是非空且不超过 64 字符的 ID。"""
    with pytest.raises(ValidationError):
        AttachmentContent(type="file", attachment_id=value)  # type: ignore[arg-type]


def test_send_run_accepts_text_and_attachment_reference() -> None:
    """有效文本与附件引用可通过校验并保持顺序。"""
    payload = SendRunReq(
        action="send",
        reasoning="high",
        content=[
            TextContent(type="text", text="读取附件"),
            AttachmentContent(type="file", attachment_id=" att-1 "),
        ],
    )
    assert payload.content[0].type == "text"
    assert payload.content[1].attachment_id == "att-1"
