"""提问期无工具附件预处理管道：问题驱动视觉解析 + 两阶段 AI 关键词规划长文档检索。

架构设计背景：
- 传统「让 Agent 自己调 `read_attachment` / `inspect_image` 工具」存在明显弊端：模型常漏调工具、
  反复分页读取耗尽步数，或用用户口语提问直接做字面搜索导致召回为空。
- 本管道将附件处理前置为确定性的提问期预处理：
  1. 图片附件：首次携带时结合用户真实问题调用 `VisionClient`，并将结果写回数据库供后续轮次零成本复用。
  2. 短中文档（`<= text_budget`）：直接全文注入 `<attachment>`，零信息损耗。
  3. 超长文档（`> text_budget`）：采用「AI 规划搜索词 -> 本地 BM25 精排召回」两阶段方案：
     - Stage 1（`plan_document_search`）：轻量无思考模型阅读紧凑目录地图（`[C1] 标题 — 摘要`），
       将用户的口语化提问（如“第三部分提到的卡死怎么避免”）转化为文档真实专业术语关键词（如“银行家算法、循环等待”）与章节号；
     - Stage 2（`select_chunks`）：基于 AI 规划的关键词执行 CJK 单字/二元词 + 英文词元 BM25 打分，叠加精确子串与目标章节加权，
       在字符预算内召回高相关片段，最终按原文顺序重组输出。
- 并发安全不变量：外部模型调用通过 `asyncio.TaskGroup` 并发提速，但数据库回写严格在主协程顺序执行，
  严禁在同一个 SQLAlchemy `AsyncSession` 上并发 `commit()`。
"""

from __future__ import annotations

import asyncio
import math
import re
import time
from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path
from subprocess import TimeoutExpired

from langchain_core.exceptions import (
    ModelAPIError,
    ModelConnectionError,
    ModelRateLimitError,
    ModelTimeoutError,
)
from langchain_core.language_models import BaseChatModel
from loguru import logger
from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator
from sqlmodel.ext.asyncio.session import AsyncSession

from app.chat.attachments import storage
from app.chat.attachments.storage import InvalidUploadError
from app.chat.attachments.vision import VisionClient
from app.chat.prompt import AttachmentBlockInput, build_doc_planner_messages
from app.chat.workspace import UnsafePathError
from app.config import settings
from app.logger import error_reason
from app.models import Attachment

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+)$")
_TOKEN_RE = re.compile(r"[a-z0-9_+#.-]+|[\u4e00-\u9fff]+", re.IGNORECASE)


@dataclass(frozen=True)
class DocumentChunk:
    """按 Markdown 标题、PDF 页码或段落预算切分的结构化文档片段。"""

    chunk_id: int
    heading: str
    body: str


class SearchPlan(BaseModel):
    """通过工具调用 Schema 校验的文档关键词与候选片段。"""

    model_config = ConfigDict(extra="forbid")
    keywords: tuple[str, ...] = Field(max_length=8, description="来自文档的检索关键词")
    chunk_ids: tuple[StrictInt, ...] = Field(max_length=6, description="当前目录地图中的片段编号")

    @field_validator("keywords")
    @classmethod
    def normalize_keywords(_cls: type[SearchPlan], value: tuple[str, ...]) -> tuple[str, ...]:
        """去掉空关键词和重复术语，保留实际检索顺序。"""
        return tuple(dict.fromkeys(word.strip() for word in value if word.strip()))


def _tokenize(text: str) -> list[str]:
    """零外部依赖的中英文混合分词：英文/数字保留词干，中文同时展开单字与相邻二元词（Bigram）。"""
    tokens: list[str] = []
    for raw in _TOKEN_RE.findall(text.lower()):
        if raw[0].isascii():
            if len(raw) >= 2 or raw.isdigit():
                tokens.append(raw)
        elif len(raw) == 1:
            tokens.append(raw)
        else:
            # 中文同时保留单字与相邻双字词，兼顾单字匹配和常见术语检索。
            tokens.extend(raw)
            tokens.extend(raw[i : i + 2] for i in range(len(raw) - 1))
    return tokens


def split_document(text: str, target_chars: int = 1500) -> list[DocumentChunk]:
    """先按 `#` 标题或 PDF 页码切分逻辑章节，再对超长章节按空行段落与定长窗口二次切分。"""
    cleaned = text.strip()
    if not cleaned:
        return []

    sections: list[tuple[str, list[str]]] = []
    heading = "正文"
    section_lines: list[str] = []

    for line in cleaned.splitlines():
        match = _HEADING_RE.match(line.strip())
        if match:
            # 新标题先结束上一节，当前标题行仍保留在正文中，切块后不会丢失章节信息。
            if any(x.strip() for x in section_lines):
                sections.append((heading, section_lines))
            heading = match.group(2).strip()[:80]
            section_lines = [line]
        else:
            section_lines.append(line)
    if any(x.strip() for x in section_lines):
        sections.append((heading, section_lines))

    chunks: list[DocumentChunk] = []
    for heading, lines in sections:
        section_text = "\n".join(lines).strip()
        if len(section_text) <= target_chars:
            chunks.append(DocumentChunk(chunk_id=len(chunks) + 1, heading=heading, body=section_text))
            continue

        paragraphs: list[str] = []
        paragraph_chars = 0
        for paragraph in re.split(r"\n\s*\n", section_text):
            paragraph = paragraph.strip()
            if not paragraph:
                continue
            # 对无空行的超长连续段落按 target_chars 硬切分，防止单个巨型块占满全部预算
            parts = [paragraph[i : i + target_chars] for i in range(0, len(paragraph), target_chars)]
            for part in parts:
                if paragraphs and paragraph_chars + len(part) + 2 > target_chars:
                    chunks.append(
                        DocumentChunk(
                            chunk_id=len(chunks) + 1, heading=heading, body="\n\n".join(paragraphs)
                        )
                    )
                    paragraphs = []
                    paragraph_chars = 0
                paragraphs.append(part)
                paragraph_chars += len(part) + 2
        if paragraphs:
            chunks.append(
                DocumentChunk(chunk_id=len(chunks) + 1, heading=heading, body="\n\n".join(paragraphs))
            )

    return chunks


def build_document_map(chunks: list[DocumentChunk], max_chars: int = 3200) -> str:
    """将片段列表渲染为紧凑目录地图（`[C编号] 章节标题 — 前 80 字预览`），供规划器与主模型全局定位。"""
    lines: list[str] = []
    total = 0
    for chunk in chunks:
        preview = re.sub(r"\s+", " ", chunk.body).strip()[:80]
        line = f"[C{chunk.chunk_id}] {chunk.heading} — {preview}"
        if total + len(line) + 1 > max_chars:
            lines.append(f"…（共 {len(chunks)} 个片段）")
            break
        lines.append(line)
        total += len(line) + 1
    return "\n".join(lines)


async def plan_document_search(
    planner_model: BaseChatModel | None,
    *,
    filename: str,
    question: str,
    doc_map: str,
    max_chunk_id: int,
) -> SearchPlan:
    """以已有工具调用能力生成类型化检索规划，失败时记录原因并使用本地检索。"""
    if planner_model is not None:
        messages = build_doc_planner_messages(filename=filename, question=question, doc_map=doc_map)
        deadline = asyncio.timeout(15)
        started = time.monotonic()
        try:
            async with deadline:
                plan = await planner_model.with_structured_output(
                    SearchPlan, method="function_calling",
                ).ainvoke(messages)
            valid_ids = {int(value) for value in re.findall(r"^\[C(\d+)\]", doc_map, re.MULTILINE)}
            if any(chunk_id not in valid_ids for chunk_id in plan.chunk_ids):
                raise ValueError("检索规划引用了输入地图中不存在的片段")
            if not plan.keywords and not plan.chunk_ids:
                raise ValueError("检索规划没有有效关键词或片段")
            return plan
        except (
            ValueError,
            TimeoutError,
            ModelAPIError,
            ModelConnectionError,
            ModelRateLimitError,
            ModelTimeoutError,
        ) as exc:
            reason = "检索规划达到 15 秒上限" if deadline.expired() else error_reason(exc)
            logger.opt(exception=exc).warning(
                "长文档检索规划未完成 filename={}；原因：{}；耗时：{:.2f} 秒；影响：继续使用本地检索",
                filename,
                reason,
                time.monotonic() - started,
            )

    fallback_keywords = tuple(dict.fromkeys(_tokenize(question)))[:8]
    # 规划器未启用或失败时仍保留本地检索能力，并用首尾片段提供基本文档结构。
    fallback_chunks = (1,) if max_chunk_id == 1 else (1, max_chunk_id)
    return SearchPlan(keywords=fallback_keywords, chunk_ids=fallback_chunks)


def select_chunks(
    chunks: list[DocumentChunk],
    plan: SearchPlan,
    *,
    budget_chars: int,
) -> list[DocumentChunk]:
    """按 BM25 与规划权重选择预算内片段，再恢复原文顺序。

    Args:
        chunks: 按原文顺序排列的文档片段。
        plan: 检索关键词及优先片段编号。
        budget_chars: 注入预算，至少保留一个最高分片段。

    Returns:
        按原文顺序排列的召回片段，空文档返回空列表。
    """
    if not chunks:
        return []

    doc_tokens = [_tokenize(f"{c.heading}\n{c.body}") for c in chunks]
    doc_counters = [Counter(tokens) for tokens in doc_tokens]
    avg_len = sum(len(t) for t in doc_tokens) / len(doc_tokens)
    query_tokens = [tok for keyword in plan.keywords for tok in _tokenize(keyword)]
    query_terms = set(query_tokens)

    df: Counter[str] = Counter()
    # 文档频率按“出现过该词的片段数”计算，同一片段重复出现不会重复计入。
    for counts in doc_counters:
        df.update(query_terms.intersection(counts))

    n_docs = len(chunks)
    preferred_ids = set(plan.chunk_ids)
    scored: list[tuple[float, int]] = []
    for index, chunk in enumerate(chunks):
        score = 0.0
        dl = len(doc_tokens[index]) or 1
        counts = doc_counters[index]
        for tok in query_tokens:
            tf = counts.get(tok, 0)
            if tf == 0:
                continue
            # BM25 同时考虑词频、稀有程度与片段长度，避免长段落仅因字数更多而占优。
            idf = math.log((n_docs - df[tok] + 0.5) / (df[tok] + 0.5) + 1.0)
            score += idf * (tf * 2.5) / (tf + 1.5 * (0.25 + 0.75 * dl / max(1.0, avg_len)))
        haystack = f"{chunk.heading}\n{chunk.body}".lower()
        for keyword in plan.keywords:
            if keyword.lower() in haystack:
                score += 3.0
        if chunk.chunk_id in preferred_ids:
            # 在词面相关性之外保留规划器指定章节的权重，帮助专业术语与口语问题对齐。
            score += 6.0
        scored.append((score, index))

    scored.sort(key=lambda item: (-item[0], item[1]))

    chosen_indices: list[int] = []
    used = 0
    for _score, index in scored:
        body_len = len(chunks[index].body) + 32
        # 至少保留最高分片段；后续片段受预算限制，避免整份长文档再次挤入主模型上下文。
        if chosen_indices and used + body_len > budget_chars:
            continue
        chosen_indices.append(index)
        used += body_len
        if used >= budget_chars:
            break

    # 未选片段已因预算不足跳过，剩余额度只会减少，无需再做相邻片段补选。
    chosen_indices.sort()
    # 选择时按相关性排序，注入时恢复原文顺序，保持公式、代码和章节叙述的阅读连续性。
    return [chunks[i] for i in chosen_indices]


async def _prepare_attachment(
    attachment: Attachment,
    *,
    question: str,
    workspace_root: Path,
    vision: VisionClient | None,
    planner_model: BaseChatModel | None,
    text_budget: int,
) -> tuple[AttachmentBlockInput, tuple[str, str] | None]:
    """预处理单个附件但不修改 ORM，返回注入载荷及可选的待回写缓存。

    Args:
        attachment: 已验证归属的附件及现有解析缓存。
        question: 当前问题，用于图片分析与长文档检索。
        workspace_root: 附件原件的存储根目录。
        vision: 可选视觉模型客户端。
        planner_model: 可选文档检索规划模型。
        text_budget: 单个附件的正文注入预算。

    Returns:
        注入载荷，以及需要回写时的 (text, extract_error)。
    """
    block = AttachmentBlockInput(
        filename=attachment.filename,
        kind=attachment.kind,
        path="",
        status="available",
        body="",
    )
    if attachment.ext.lower() not in storage.SUPPORTED_EXTS:
        return replace(block, status="unsupported", body="附件格式不受支持。"), None
    try:
        # 只解析一次路径；非法路径不能在已降级为 read_failed 后又被重新解析并抛错。
        path = storage.get_attachment_path(attachment, workspace_root)
        block = replace(block, path=str(path))
        if not path.is_file():
            status = "read_failed" if path.exists() else "original_missing"
            return replace(block, status=status, body="附件原件缺失或不可读取，请勿假设其内容。"), None
    except (UnsafePathError, OSError):
        return replace(block, status="read_failed", body="附件原件路径无效或不可读取。"), None

    if attachment.kind == storage.KIND_IMAGE:
        if attachment.text:
            # 已保存的解析结果直接复用，避免同一附件随追问重复调用视觉模型。
            return replace(block, body=attachment.text), None
        if vision is None or not vision.enabled:
            error = "视觉模型未启用，无法解析图片（请检查 config.yaml 中 models.vision）"
            return replace(block, status="vision_unavailable", body=error), (
                "",
                error,
            )
        try:
            data = await asyncio.to_thread(path.read_bytes)
            analyzed = await vision.analyze_image(
                data, attachment.mime, attachment.filename, question
            )
            if not analyzed:
                error = "视觉模型未返回有效内容"
                return replace(
                    block, status="extraction_failed", body=error
                ), ("", error)
            return replace(block, body=analyzed), (
                analyzed,
                "",
            )
        except (
            OSError,
            TimeoutError,
            ModelAPIError,
            ModelConnectionError,
            ModelRateLimitError,
            ModelTimeoutError,
        ) as exc:
            error = f"图片视觉解析暂不可用（{type(exc).__name__}）"
            logger.opt(exception=exc).warning(
                "图片视觉解析未完成 att_id={} filename={}；原因：{}；影响：保留附件并标记解析不可用",
                attachment.id,
                attachment.filename,
                error_reason(exc),
            )
            return replace(block, status="extraction_failed", body=error), (
                "",
                error,
            )

    update = None
    text, extract_error = attachment.text, attachment.extract_error
    if not text and not extract_error:
        # 文档提取进入本轮可观测生命周期，上传接口只保存原件。
        from zipfile import BadZipFile

        import fitz
        from docx.opc.exceptions import PackageNotFoundError
        from lxml.etree import XMLSyntaxError

        try:
            data = await asyncio.to_thread(path.read_bytes)
        except OSError:
            # 读取与存在性检查之间文件仍可能被移走；瞬时 I/O 错误不写成永久解析缓存。
            return replace(block, status="read_failed", body="附件原件已丢失或暂不可读取。"), None
        try:
            text = await asyncio.to_thread(storage.extract_document_text, attachment.ext, data)
            update = (text, "")
        except (
            BadZipFile,
            fitz.FileDataError,
            fitz.EmptyFileError,
            PackageNotFoundError,
            XMLSyntaxError,
            UnicodeError,
            InvalidUploadError,
            TimeoutExpired,
        ) as exc:
            logger.opt(exception=exc).warning(
                "文档文本提取未完成 att_id={} filename={}；原因：{}；影响：保留原件并标记解析失败",
                attachment.id,
                attachment.filename,
                error_reason(exc),
            )
            # 转换超时不代表文件损坏，不缓存为永久格式错误，后续提问仍允许重试。
            extract_error = (
                "文档转换超时，请稍后重试"
                if isinstance(exc, TimeoutExpired)
                else f"文档格式无法解析（{type(exc).__name__}）"
            )
            update = None if isinstance(exc, TimeoutExpired) else ("", extract_error)

    if extract_error:
        return (
            replace(
                block,
                status="extraction_failed",
                body=f"文档文本提取失败：{extract_error}",
            ),
            update,
        )
    if not text:
        return (
            replace(
                block,
                status="empty",
                body="文档无可提取文本（可能为纯扫描图片 PDF）。",
            ),
            update,
        )
    if len(text) <= text_budget:
        return replace(block, body=text), update

    chunks = split_document(text)
    doc_map = build_document_map(chunks)
    plan = await plan_document_search(
        planner_model,
        filename=attachment.filename,
        question=question,
        doc_map=doc_map,
        max_chunk_id=len(chunks),
    )
    # 先为目录和说明预留空间，再使用剩余预算选择正文片段。
    selected = select_chunks(
        chunks, plan, budget_chars=max(2000, text_budget - len(doc_map) - 300)
    )
    keywords_text = "、".join(plan.keywords) if plan.keywords else "默认结构"
    section_blocks = [f"### [C{c.chunk_id}] {c.heading}\n{c.body}" for c in selected]
    composed = (
        f"[文档总长 {len(text)} 字，已按 AI 规划关键词（{keywords_text}）召回 {len(selected)}/{len(chunks)} 个关键片段]\n\n"
        f"#### 文档目录概览\n{doc_map}\n\n"
        f"#### 召回正文片段\n" + "\n\n".join(section_blocks)
    )
    return replace(block, body=composed), update


async def prepare_attachments(
    session: AsyncSession,
    *,
    attachments: list[Attachment],
    question: str,
    workspace_root: Path,
    vision: VisionClient | None = None,
    planner_model: BaseChatModel | None = None,
) -> list[AttachmentBlockInput]:
    """并发解析附件、顺序回写缓存，直接返回本轮提示词所需的附件块。"""
    if not attachments:
        return []
    text_budget = max(4000, settings.chat.max_extract_chars // len(attachments))

    # 并发阶段只读取附件并执行模型请求，不在多个协程中共享写入同一个数据库会话。
    async with asyncio.TaskGroup() as group:
        tasks = [
            group.create_task(
                _prepare_attachment(
                    attachment,
                    question=question,
                    workspace_root=workspace_root,
                    vision=vision,
                    planner_model=planner_model,
                    text_budget=text_budget,
                )
            )
            for attachment in attachments
        ]
    prepared: list[AttachmentBlockInput] = []
    # 按输入顺序在主协程回写；任一任务失败时 TaskGroup 会先取消并回收兄弟协程。
    for attachment, task in zip(attachments, tasks, strict=True):
        item, db_update = task.result()
        if db_update is not None:
            attachment.text, attachment.extract_error = db_update
            session.add(attachment)
        prepared.append(item)
    await session.flush()
    return prepared
