"""联网网页抓取工具：请求 URL，并将 HTML 提取为有界的 Markdown 正文或文本。"""

import asyncio

import aiohttp
from langchain_core.tools import tool
from trafilatura import extract

from app.agent.execution.contracts import search_slot

_MAX_BODY_BYTES = 2 * 1024 * 1024
_MAX_CONTENT_CHARS = 16_000


@tool
async def webfetch(url: str) -> dict:
    """获取指定网页的内容及链接。

    用于阅读搜索结果、技术文档、文章或用户提供的网页。
    HTML 优先提取 Markdown 正文，其余响应按文本读取（自动限制超时与返回长度）。

    多个独立网页可在同一次响应中并行抓取；与 search_knowledge、web_search 合计每轮最多同时 5 个在途请求，不限制总调用次数。

    Args:
        url: 需要访问的网页 URL。
    """
    try:
        # 抓取、正文提取与请求长度控制都在同一并发许可内，失败或取消由上下文管理器释放许可。
        async with search_slot():
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=20, connect=8),
                headers={"User-Agent": "Mentorly-WebFetch/1.0"},
            ) as client:
                async with client.get(
                    url,
                    allow_redirects=True,
                    max_redirects=5,
                ) as response:
                    response.raise_for_status()
                    chunks: list[bytes] = []
                    total = 0
                    truncated = False
                    async for chunk in response.content.iter_chunked(65536):
                        remaining = _MAX_BODY_BYTES - total
                        if remaining <= 0:
                            truncated = True
                            break
                        if len(chunk) > remaining:
                            chunks.append(chunk[:remaining])
                            total += remaining
                            truncated = True
                            break
                        chunks.append(chunk)
                        total += len(chunk)
                    body = b"".join(chunks)
                    final_url = str(response.url)

                    if response.content_type in {
                        "text/html",
                        "application/xhtml+xml",
                    }:
                        content = await asyncio.to_thread(
                            extract,
                            body,
                            url=final_url,
                            output_format="markdown",
                            include_links=True,
                            include_tables=True,
                            include_comments=False,
                            with_metadata=True,
                        )
                        if not content:
                            content = body.decode(response.charset or "utf-8", errors="replace")
                    else:
                        content = body.decode(response.charset or "utf-8", errors="replace")

                    if len(content) > _MAX_CONTENT_CHARS:
                        content = content[:_MAX_CONTENT_CHARS]
                        truncated = True
                    if truncated:
                        content = f"{content}\n\n[正文已按上限截断]"
                    return {
                        "url": final_url,
                        "content": content,
                    }
    except (
        aiohttp.ClientError,
        asyncio.TimeoutError,
        OSError,
        ValueError,
        LookupError,
    ) as exc:
        return {
            "url": url,
            "error": str(exc),
        }
