"""输入 Token 估算：运行开始时一次性统计输入总量并按消息类型给出占比来源。"""

from __future__ import annotations

import json
from collections.abc import Sequence
from functools import lru_cache
from typing import Any

from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.tools import BaseTool

_MESSAGE_OVERHEAD = 4
_IMAGE_TOKENS = 1024
_BREAKDOWN_ORDER = ("system", "tools", "user", "assistant", "tool")


@lru_cache(maxsize=1)
def _encoding() -> Any | None:
    """惰性加载 tiktoken 编码器；不可用时返回 None 走字符启发式估算。"""
    try:
        import tiktoken

        return tiktoken.get_encoding("o200k_base")
    except Exception:
        return None


def estimate_text(text: str) -> int:
    """估算单段文本的 Token 数。"""
    if not text:
        return 0
    encoding = _encoding()
    if encoding is not None:
        return len(encoding.encode(text, disallowed_special=()))
    cjk = sum(1 for char in text if "\u4e00" <= char <= "\u9fff")
    return cjk + max(1, (len(text) - cjk + 3) // 4)


def _content_parts(message: BaseMessage) -> tuple[str, int]:
    """提取消息文本并统计内联图片块数量。"""
    content = message.content
    if isinstance(content, str):
        return content, 0
    texts: list[str] = []
    images = 0
    for block in content or ():
        if isinstance(block, str):
            texts.append(block)
        elif isinstance(block, dict):
            if block.get("type") == "text":
                texts.append(str(block.get("text") or ""))
            elif block.get("type") in ("image_url", "image"):
                images += 1
    return "\n".join(texts), images


def _tool_tokens(tools: Sequence[BaseTool]) -> int:
    """按工具名称、描述与参数 Schema 估算工具定义 Token。"""
    total = 0
    for tool in tools:
        schema = json.dumps(tool.args or {}, ensure_ascii=False, default=str)
        total += estimate_text(f"{tool.name}\n{tool.description}\n{schema}")
    return total


def estimate_input(
    system_prompt: str,
    tools: Sequence[BaseTool],
    messages: Sequence[BaseMessage],
) -> tuple[int, list[dict[str, Any]]]:
    """一次性估算本次运行的输入 Token 总量，并返回按消息类型汇总的分布。"""
    totals = {key: 0 for key in _BREAKDOWN_ORDER}
    totals["system"] += estimate_text(system_prompt)
    totals["tools"] += _tool_tokens(tools)
    for message in messages:
        text, images = _content_parts(message)
        tokens = estimate_text(text) + _MESSAGE_OVERHEAD + images * _IMAGE_TOKENS
        if isinstance(message, AIMessage):
            if message.tool_calls:
                tokens += estimate_text(
                    json.dumps(message.tool_calls, ensure_ascii=False, default=str)
                )
            key = "assistant"
        elif isinstance(message, ToolMessage):
            key = "tool"
        elif isinstance(message, SystemMessage):
            key = "system"
        else:
            key = "user"
        totals[key] += tokens
    total = sum(totals.values())
    breakdown = [{"type": key, "tokens": value} for key, value in totals.items() if value > 0]
    return total, breakdown
