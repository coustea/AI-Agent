"""自定义外部工具：当前只有可选联网搜索。"""

from __future__ import annotations

from langchain_core.tools import BaseTool
from langchain_tavily import TavilySearch

from app.config import AppSettings, settings


def build_search_tools(cfg: AppSettings | None = None) -> list[BaseTool]:
    """按配置装配联网搜索工具；未配置 Tavily 凭据时返回空列表。

    Args:
        cfg: 应用配置，省略时使用全局配置。

    Returns:
        已配置的搜索工具列表，凭据缺失时为空，避免向模型暴露必然失败的工具。
    """
    config = cfg or settings
    if config.search.provider != "tavily" or not config.search.api_key:
        return []
    return [
        TavilySearch(
            name="web_search",
            description=(
                "联网搜索最新资料。当问题涉及你不确定的事实、版本号、API 变更，或学习者明确要求查资料时使用。"
                "不要用于本可凭基础知识直接回答的常规问题。"
            ),
            max_results=config.search.max_results,
            tavily_api_key=config.search.api_key,
        )
    ]
