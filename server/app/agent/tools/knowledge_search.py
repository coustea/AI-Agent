"""检索本地公共知识库与用户个人知识库的 LangChain 工具适配层。"""

from __future__ import annotations

import asyncio
from typing import Literal

from langchain_core.tools import ToolException, tool

from app.agent.execution.contracts import current_run_context, search_slot
from app.rag import store


@tool("search_knowledge", response_format="content_and_artifact")
async def search_knowledge(
    query: str,
    scope: Literal["all", "public", "personal"] = "all",
) -> tuple[str, dict[str, list[dict[str, str]]]]:
    """检索本地计算机公共知识库与用户个人知识库（课程讲义、笔记与教材）。

    多个彼此独立的检索可在同一次响应中并行调用；三类搜索/抓取工具每轮合计最多同时 5 个在途请求，不限制总调用次数。

    Args:
        query: 一组紧密相关的中英文术语或具体问题，如「TCP 三次握手」。同一主题的关键词合并为一次组合查询，避免把列表或表格拆成逐项检索。
        scope: 检索范围；all 同时查个人知识库与公共知识库，personal 仅查用户个人知识库，public 仅查公共教材库。

    Returns:
        最相关的原文章节摘录、出处与前端来源元数据。
    """
    ctx = current_run_context()
    if ctx is None:
        if scope == "personal":
            raise ToolException("检索个人知识库需要当前用户身份")
        raise ToolException("检索知识库需要 Agent 运行上下文")
    try:
        # 三类搜索/抓取工具共用单轮并发许可；超出的调用排队等待，而不是拒绝或计入总次数。
        async with search_slot():
            hits = await asyncio.to_thread(
                store.search,
                query,
                user_id=ctx.principal.user_id,
                scope=scope,
            )
    except ValueError as exc:
        raise ToolException(str(exc)) from exc
    except Exception as exc:
        raise ToolException("知识库向量检索失败，请检查嵌入服务和 Chroma 索引") from exc

    excerpts: list[str] = []
    sources: list[dict[str, str]] = []
    for hit in hits:
        source = {
            "source_type": hit["source_type"],
            "title": hit["filename"],
            "heading": hit["heading"],
            "collection_name": hit.get("collection_name", ""),
            "url": hit.get("url", ""),
            "license": hit.get("license", ""),
        }
        sources.append(source)
        citation = source["collection_name"] or source["url"]
        reference = " · ".join(filter(None, [source["title"], source["heading"], citation, source["license"]]))
        excerpts.append(f"{reference}\n{hit['body']}")
    return "\n\n".join(excerpts) or "未检索到相关知识库片段。", {"sources": sources}
