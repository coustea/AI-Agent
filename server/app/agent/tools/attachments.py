"""会话附件只读检索与长文档按需检索工具。"""

from __future__ import annotations

import asyncio
import json
from dataclasses import asdict
from typing import Literal

from deepagents.backends import CompositeBackend
from langchain_core.tools import BaseTool, ToolException, tool

from app.agent.harness.context.images import mark_current_attachment_accessed
from app.agent.runtime.backend import resolve_target
from app.agent.runtime.contracts import AttachmentFinder
from app.core.config import settings
from app.storage.documents import read_document_excerpt


def build_find_attachments_tool(find_attachments: AttachmentFinder) -> BaseTool:
    """构建绑定当前会话与可见边界的历史附件只读查询工具。"""

    @tool("find_attachments")
    async def find_attachments_tool(
        query: str = "",
        kind: Literal["all", "image", "document", "pdf", "docx", "doc", "text"] = "all",
        attachment_id: str = "",
        position: int | None = None,
        message_position: int | None = None,
        include_analyses: bool = False,
        limit: int = 10,
        analyses_limit: int = 5,
    ) -> str:
        """按消息发送顺序与块顺序查询当前会话已发送的图片或文档，不依赖对话摘要。

        Args:
            query: 按文件名或所属提问片段过滤的关键词，留空表示不过滤。
            kind: 附件类别过滤；all 为全部，document 为所有非图片文档。
            attachment_id: 指定要查询的附件 ID，留空表示不限。
            position: 按发送顺序定位（1 表示最早发送的第 1 项，-1 表示最近发送的最后 1 项）；不指定返回列表。
            message_position: 按用户消息序号定位（1 表示第 1 条用户消息，-1 表示最近 1 条）；不指定则跨全部消息。
            include_analyses: 是否附带该附件在先前已完成轮次中的有效分析记录。
            limit: 最多返回的候选条数（1-50）。
            analyses_limit: 当 include_analyses 为真时，每个候选最多返回的最近分析条数（1-20）。

        Returns:
            包含发送顺序、块位置、附件身份、可读路径及可选历史分析的 JSON 文本。
        """
        # 对模型传入的条数做硬边界限制，防止一次查询拉回过多附件撑爆上下文。
        result = await find_attachments(
            query=query,
            kind=kind,
            attachment_id=attachment_id,
            position=position,
            message_position=message_position,
            include_analyses=include_analyses,
            limit=max(1, min(50, limit)),
            analyses_limit=max(1, min(20, analyses_limit)),
        )
        return json.dumps(asdict(result), ensure_ascii=False)

    return find_attachments_tool


def build_search_document_tool(
    find_attachments: AttachmentFinder,
    backend: CompositeBackend,
    *,
    agent_name: str = "tutor",
) -> BaseTool:
    """构建长文档按当前问题检索原文片段的工具，检索本身不产生分析记录。"""

    @tool
    async def search_document(
        attachment_id: str,
        query: str,
        max_chars: int = 8000,
    ) -> str:
        """按新问题检索当前会话已发送文档的提取全文，返回最相关的原文片段。

        Args:
            attachment_id: 通过 find_attachments 或当前消息获得的附件 ID。
            query: 需要查找的章节标题、关键词或具体问题。
            max_chars: 本次返回的最大字符数，受全局提取预算上限约束。

        Returns:
            按文档原文顺序排列的相关片段文本；若不可检索则返回说明。

        Raises:
            ToolException: 附件不存在、未随本会话消息发送或提取文本不可读取。
        """
        # 先确认附件属于当前会话，再决定后续解析路径；越权或不存在统一抛 ToolException。
        found = await find_attachments(attachment_id=attachment_id, limit=1)
        if not found.items:
            raise ToolException(f"当前会话已发送消息中不存在附件：{attachment_id}")
        item = found.items[0]
        if item.kind == "image":
            # 图片没有提取全文，需要走视觉工具或 read_file 查看原图。
            raise ToolException(f"附件 {item.filename} 是图片，请使用 read_file 或 review 读取原图。")
        if item.extract_error:
            # 提取有告警时把告警与原件路径一并返回，模型可尝试读取原件。
            return f"文档《{item.filename}》提取存在告警：{item.extract_error}；原件路径：{item.path}"
        if not item.extracted_path:
            # 扫描件等未提取出文本的文档，引导模型改用原件路径或其他工具。
            return f"文档《{item.filename}》没有可检索的提取正文（例如扫描件），原件路径：{item.path}"
        try:
            path = resolve_target(item.extracted_path, backend)
        except (OSError, ValueError, RuntimeError) as exc:
            raise ToolException(f"无法定位文档提取文件：{exc}") from exc
        if not path.is_file():
            raise ToolException(f"文档提取文件缺失：{item.extracted_path}")
        # 返回片段长度受模型请求与全局提取上限双重约束，防止单次检索塞入整本书。
        budget = min(max(500, max_chars), settings.chat.max_extract_chars)
        excerpt = await asyncio.to_thread(read_document_excerpt, path, query, budget)
        if not excerpt.strip():
            return f"文档《{item.filename}》未检索到可分析正文，原件路径：{item.path}"
        # 仅当工具实际返回非空原文片段时才登记已读；检索命中本身不生成分析记录。
        mark_current_attachment_accessed(agent_name, item.attachment_id)
        header = (
            f"文档：{item.filename}（attachment_id={item.attachment_id}，"
            f"全文：{item.extracted_path}，共 {item.text_length} 字）"
        )
        return f"{header}\n{excerpt}"

    return search_document
