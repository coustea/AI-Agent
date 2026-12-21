"""联网网页抓取工具：请求 URL，并将 HTML 提取为 Markdown 正文或按文本返回。"""

import asyncio

import aiohttp
from langchain_core.tools import tool
from trafilatura import extract


@tool
async def webfetch(url: str) -> dict:
    """获取指定网页的内容及链接。

    用于阅读搜索结果、技术文档、文章或用户提供的网页。
    HTML 优先提取 Markdown 正文，其余响应按文本读取。

    Args:
        url: 需要访问的网页 URL。
    """
    try:
        # 创建独立的异步 HTTP 会话，不设置请求超时
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=None),
            headers={"User-Agent": "Mentorly-WebFetch/1.0"},
        ) as client:

            # 自动跟随重定向，不限制访问地址及重定向次数
            async with client.get(
                url,
                allow_redirects=True,
                max_redirects=0,
            ) as response:
                response.raise_for_status()

                # 完整读取响应，保留重定向后的最终网页地址
                body = await response.read()
                final_url = str(response.url)

                if response.content_type in {
                    "text/html",
                    "application/xhtml+xml",
                }:
                    # 在工作线程中提取 Markdown 正文，避免阻塞事件循环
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

                    # 正文提取失败时保留原始网页文本
                    if not content:
                        content = await response.text(errors="replace")
                else:
                    # 非 HTML 响应直接按文本读取，不限制内容类型
                    content = await response.text(errors="replace")

                # 返回完整提取结果，不截断正文
                return {
                    "url": final_url,
                    "content": content,
                }

    except (
        aiohttp.ClientError,
        OSError,
        ValueError,
        LookupError,
    ) as exc:
        # 将网络或解析错误交给 Agent 处理
        return {
            "url": url,
            "error": str(exc),
        }
