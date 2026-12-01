"""联网检索工具构建；未配置供应商时返回 None，由 Agent 决定是否注册。"""

from __future__ import annotations

from typing import Any

from langchain_core.tools import BaseTool, tool
from langchain_tavily import TavilySearch

from app.config import AppSettings

# 单条检索结果保留的正文字符数：摘要足够支撑判断，避免把整页内容塞进上下文。
_RESULT_CHARS = 400


def format_search_results(payload: Any, limit: int) -> str:
    """把供应商返回压缩成紧凑条目，保留标题、链接与摘要。

    Args:
        payload: 检索工具原始返回，通常是包含 results 的字典。
        limit: 最多保留的结果条数。

    Returns:
        适合模型直接阅读的纯文本结果。
    """
    if isinstance(payload, str):
        return payload
    if not isinstance(payload, dict):
        return str(payload)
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


def build_web_search(cfg: AppSettings) -> BaseTool | None:
    """按搜索配置构建联网检索工具。

    Args:
        cfg: 运行配置。

    Returns:
        Tavily 检索工具；未启用 Tavily 或缺少凭据时返回 None。
    """
    search = cfg.search
    if search.provider != "tavily" or not search.api_key:
        return None
    # 只向模型暴露 query 参数：完整供应商 Schema 的参数说明会占用大量请求预算，
    # 且多数高级参数在通用任务中并不需要。
    client = TavilySearch(
        name="web_search",
        max_results=search.max_results,
        tavily_api_key=search.api_key,
    )

    @tool("web_search")
    async def web_search(query: str) -> str:
        """联网搜索最新资料。用于确认不确定的事实、版本号、API 变更或需要外部资料佐证的问题。

        Args:
            query: 检索关键词或一句具体的问题描述。

        Returns:
            检索到的标题、链接与摘要，已压缩为紧凑文本。
        """
        payload = await client.ainvoke({"query": query})
        return format_search_results(payload, search.max_results)

    return web_search
