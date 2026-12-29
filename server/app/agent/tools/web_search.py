"""联网搜索工具：通过 Tavily 获取最新网络资料并压缩为紧凑文本。"""

from __future__ import annotations

from functools import cache
import re
from typing import Any

from langchain_core.tools import ToolException, tool
from langchain_tavily import TavilySearch

from app.agent.execution.contracts import search_slot
from app.config.config import settings

# 单条检索结果保留的正文字符数：摘要足够支撑判断，避免把整页内容塞进上下文。
_RESULT_CHARS = 400


@cache
def get_search_client() -> TavilySearch:
    """读取全局搜索配置，延迟创建并复用 Tavily 检索客户端。"""
    cfg = settings.search
    if not cfg.api_key:
        # 缓存函数不缓存异常，因此未配置时每次调用都会重新检查配置并报错。
        raise ToolException("联网搜索未配置，请检查 config.yaml 中的 search.api_key")
    # handle_tool_error=False 让供应商异常原样上抛，由 ToolErrorMiddleware 统一转换回执。
    return TavilySearch(
        name="web_search",
        max_results=cfg.max_results,
        tavily_api_key=cfg.api_key,
        handle_tool_error=False,
    )


_STATUS_CODE_RE = re.compile(r"\b(401|402|403|429|432)\b")


@tool
async def web_search(query: str) -> str:
    """联网搜索最新资料。用于确认不确定的事实、版本号、API 变更或需要外部资料佐证的问题。

    多个独立查询可在同一次响应中并行调用；与 search_knowledge、webfetch 合计每轮最多同时 5 个在途请求，不限制总调用次数。

    Args:
        query: 检索关键词或一句具体的问题描述。

    Returns:
        检索到的标题、链接与摘要，已压缩为紧凑文本。

    Raises:
        ToolException: 搜索未配置或供应商返回调用错误。
    """
    client = get_search_client()
    # 只将真实供应商请求放入共享并发闸门，避免配置检查占额度；排队调用不会被丢弃。
    async with search_slot():
        payload: dict[str, Any] = await client.ainvoke({"query": query})
    if "error" in payload:
        # Tavily 把错误放在返回载荷中而非抛异常；透传关键状态码避免 Agent 反复无效重试。
        cause = payload["error"]
        raw_err = str(cause)
        code_match = _STATUS_CODE_RE.search(raw_err)
        if code_match:
            code = code_match.group(1)
            msg = (
                f"联网搜索服务不可用（HTTP {code}，配额/鉴权受限）。"
                "本轮请勿重试 web_search，请改用 search_knowledge、webfetch 已知官方文档或现有知识作答"
            )
        else:
            msg = "联网搜索服务调用失败，请勿连续重试相同查询"
        raise ToolException(msg) from (
            cause if isinstance(cause, BaseException) else None
        )
    answer = payload.get("answer")
    results = payload.get("results") or []
    lines: list[str] = []
    # 可选摘要只保留前 400 字符；每条结果的标题、链接、正文统一压成多行紧凑文本。
    if isinstance(answer, str) and answer.strip():
        lines.append(f"摘要：{' '.join(answer.split())[:_RESULT_CHARS]}")
    for item in list(results)[: settings.search.max_results]:
        if not isinstance(item, dict):
            continue
        title = " ".join(str(item.get("title") or "").split())
        url = str(item.get("url") or "")
        content = " ".join(str(item.get("content") or "").split())[:_RESULT_CHARS]
        lines.append(f"- {title}\n  {url}\n  {content}".rstrip())
    return "\n".join(lines) or "没有检索到可用结果"
