"""SkillReadMiddleware：读取公共技能 SKILL.md 时自动补足完整行数上限。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from langchain.agents.middleware.types import ToolCallRequest
from langchain_core.messages import ToolMessage
from langgraph.types import Command

from app.agent.execution.middleware.skill_read import SkillReadMiddleware


async def _invoke(
    call: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """通过真实中间件执行一次工具调用，返回进入 handler 的参数与调用前参数副本。"""
    original = {**call, "args": dict(call.get("args") or {})}
    seen: dict[str, Any] = {}

    async def handler(
        request: ToolCallRequest,
    ) -> ToolMessage | Command[Any]:
        seen.update(request.tool_call)
        return ToolMessage(content="ok", tool_call_id=request.tool_call["id"], name="read_file")

    request = ToolCallRequest(
        tool_call=call, tool=None, state={}, runtime=None,  # type: ignore[arg-type]
    )
    result = await SkillReadMiddleware().awrap_tool_call(request, handler)
    assert isinstance(result, ToolMessage)
    assert call == original
    return seen, original


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("file_path", "limit", "expected"),
    [
        ("/skills/pptx/SKILL.md", None, 1000),
        ("skills/docx/SKILL.md", 100, 1000),
        ("/skills/pdf/SKILL.md", 999, 1000),
        ("/skills/pptx/SKILL.md", 1000, 1000),
        ("/skills/pptx/SKILL.md", 2000, 2000),
    ],
)
async def test_skill_read_raises_limit_for_skill_md(
    file_path: str,
    limit: int | None,
    expected: int,
) -> None:
    """读取技能 SKILL.md 时至少补足到完整文档上限，已有更高上限保持不变。"""
    args: dict[str, Any] = {"file_path": file_path}
    if limit is not None:
        args["limit"] = limit
    call = {"id": "call-1", "name": "read_file", "args": args}
    seen, _ = await _invoke(call)
    assert seen["args"]["limit"] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "call",
    [
        {"id": "c1", "name": "read_file", "args": {"file_path": "/skills/pptx/scripts/build.py"}},
        {"id": "c2", "name": "read_file", "args": {"file_path": "attachments/a.md", "limit": 50}},
        {"id": "c3", "name": "write_file", "args": {"file_path": "/skills/pptx/SKILL.md", "content": "x"}},
        {"id": "c4", "name": "read_file", "args": {"file_path": "/skills/pptx/other.md"}},
    ],
)
async def test_non_skill_md_calls_are_unchanged(call: dict[str, Any]) -> None:
    """非 SKILL.md 读取或其他工具调用保持原参数，不附加 limit。"""
    seen, original = await _invoke(call)
    assert seen["args"] == original["args"]
