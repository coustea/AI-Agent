"""联网检索工具：直接复用应用级共享 TavilySearch 客户端，由 Agent 按配置决定是否注册。"""

from __future__ import annotations

from functools import cache
from typing import Any

from langchain_core.tools import ToolException, tool
from langchain_tavily import TavilySearch

from app.config import SearchSettings, settings

# 单条检索结果保留的正文字符数：摘要足够支撑判断，避免把整页内容塞进上下文。
_RESULT_CHARS = 400


@cache
def get_search_client(cfg: SearchSettings) -> TavilySearch:
    """按不可变搜索配置延迟创建并复用 Tavily 检索客户端。"""
    if not cfg.api_key:
        raise ToolException("联网搜索未配置，请检查 config.yaml 中的 search.api_key")
    return TavilySearch(
        name="web_search",
        max_results=cfg.max_results,
        tavily_api_key=cfg.api_key,
        handle_tool_error=False,
    )


def format_search_results(payload: dict[str, Any], limit: int) -> str:
    """把供应商返回压缩成紧凑条目，保留标题、链接与摘要。

    Args:
        payload: 检索工具原始返回，通常是包含 results 的字典。
        limit: 最多保留的结果条数。

    Returns:
        适合模型直接阅读的纯文本结果。
    """
    answer = payload.get("answer")
    results = payload.get("results") or []
    lines: list[str] = []
    if isinstance(answer, str) and answer.strip():
        lines.append(f"摘要：{' '.join(answer.split())[:_RESULT_CHARS]}")
    for item in list(results)[:limit]:
        if not isinstance(item, dict):
            continue
        title = " ".join(str(item.get("title") or "").split())
        url = str(item.get("url") or "")
        content = " ".join(str(item.get("content") or "").split())[:_RESULT_CHARS]
        lines.append(f"- {title}\n  {url}\n  {content}".rstrip())
    return "\n".join(lines) or "没有检索到可用结果"


@tool
async def web_search(query: str) -> str:
    """联网搜索最新资料。用于确认不确定的事实、版本号、API 变更或需要外部资料佐证的问题。

    Args:
        query: 检索关键词或一句具体的问题描述。

    Returns:
        检索到的标题、链接与摘要，已压缩为紧凑文本。
    """
    search = settings.search
    client = get_search_client(search)
    payload = await client.ainvoke({"query": query})
    if "error" in payload:
        raise ToolException("联网搜索服务调用失败，请稍后重试") from payload["error"]
    return format_search_results(payload, search.max_results)
