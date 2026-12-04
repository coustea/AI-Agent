"""提问期附件预处理：保留图片原件引用，统一提取和检索文档文字。"""

from __future__ import annotations

import asyncio
import math
import re
from collections import Counter
from dataclasses import dataclass, replace
from subprocess import TimeoutExpired

from loguru import logger
from sqlmodel.ext.asyncio.session import AsyncSession

from app.chat.attachments import storage
from app.chat.prompt import AttachmentBlockInput
from app.chat.workspace import ChatPrincipal, UnsafePathError
from app.config import AppSettings
from app.logger import error_reason, log_exception
from app.models import Attachment

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+)$")


def _tokenize(text: str) -> list[str]:
    tokens: list[str] = []
    for part in re.findall(r"[a-z0-9_+#.-]+|[\u4e00-\u9fff]+", text.lower()):
        if part[0].isascii():
            if len(part) > 1:
                tokens.append(part)
        else:
            tokens.extend(part)
            tokens.extend(part[index:index + 2] for index in range(len(part) - 1))
    return tokens


@dataclass(frozen=True)
class DocumentChunk:
    chunk_id: int
    heading: str
    body: str


def split_document(text: str, chunk_chars: int = 1500) -> list[DocumentChunk]:
    """按标题和段落切分文档，超长段落再按字符数切分。"""
    sections: list[tuple[str, str]] = []
    heading = "正文"
    lines: list[str] = []

    for line in text.strip().splitlines():
        match = _HEADING_RE.match(line.strip())
        if match:
            if any(item.strip() for item in lines):
                sections.append((heading, "\n".join(lines).strip()))
            heading = match.group(2).strip()[:80]
            lines = [line]
        else:
            lines.append(line)

    if any(item.strip() for item in lines):
        sections.append((heading, "\n".join(lines).strip()))

    chunks: list[DocumentChunk] = []
    for heading, section in sections:
        paragraphs = [part.strip() for part in re.split(r"\n\s*\n", section) if part.strip()]
        current = ""

        for paragraph in paragraphs:
            parts = [
                paragraph[index:index + chunk_chars]
                for index in range(0, len(paragraph), chunk_chars)
            ]
            for part in parts:
                if current and len(current) + len(part) + 2 > chunk_chars:
                    chunks.append(DocumentChunk(len(chunks) + 1, heading, current))
                    current = ""
                current = f"{current}\n\n{part}".strip()

        if current:
            chunks.append(DocumentChunk(len(chunks) + 1, heading, current))

    return chunks


def select_chunks(
    chunks: list[DocumentChunk],
    question: str,
    budget_chars: int,
) -> list[DocumentChunk]:
    """使用问题词项进行本地 BM25 检索，不额外请求大模型。"""
    if not chunks:
        return []

    documents = [
        Counter(_tokenize(f"{chunk.heading}\n{chunk.body}"))
        for chunk in chunks
    ]
    lengths = [sum(counts.values()) for counts in documents]
    average_length = sum(lengths) / len(lengths) or 1
    terms = set(_tokenize(question))
    document_frequency = Counter(
        term for term in terms
        for counts in documents
        if counts.get(term, 0)
    )
    ranked: list[tuple[float, int]] = []

    for index, counts in enumerate(documents):
        length = lengths[index] or 1
        score = 0.0
        for term in terms:
            frequency = counts.get(term, 0)
            if frequency:
                df = document_frequency[term]
                inverse_frequency = math.log(1 + (len(chunks) - df + 0.5) / (df + 0.5))
                score += inverse_frequency * frequency * 2.5 / (
                    frequency + 1.5 * (0.25 + 0.75 * length / average_length)
                )
        ranked.append((score, index))

    selected: list[int] = []
    used = 0
    for _, index in sorted(ranked, key=lambda item: (-item[0], item[1])):
        size = len(chunks[index].body) + 32
        if selected and used + size > budget_chars:
            continue
        selected.append(index)
        used += size
        if used >= budget_chars:
            break

    return [chunks[index] for index in sorted(selected)]


async def _prepare_attachment(
    attachment: Attachment,
    *,
    principal: ChatPrincipal,
    question: str,
    text_budget: int,
) -> tuple[AttachmentBlockInput, tuple[str, str] | None]:
    """准备当前附件的有界预览及按需阅读入口。"""
    block = AttachmentBlockInput(
        attachment_id=attachment.id,
        filename=attachment.filename,
        kind=attachment.kind,
        path="",
        status="available",
        body="",
        mime=attachment.mime,
        sha256=attachment.sha256,
    )

    if attachment.ext.lower() not in storage.SUPPORTED_EXTS:
        return replace(block, status="unsupported", body="附件格式不受支持。"), None

    workspace_root = principal.workspace_dir.parent.parent
    conversation_root = principal.workspace_dir.resolve()
    try:
        path = storage.get_attachment_path(attachment, workspace_root)
        stored = path.relative_to(conversation_root).as_posix()
        block = replace(block, path="/" + stored, stored=stored)
        if not path.is_file():
            logger.warning("附件原件缺失 attachment_id={} filename={} path={}", attachment.id, attachment.filename, path)
            return replace(
                block,
                status="original_missing",
                body="附件原件不存在或不可读取。",
            ), None
    except (UnsafePathError, OSError, ValueError) as exc:
        log_exception(exc,
            "附件路径不可用 attachment_id={} filename={}；原因：{}", attachment.id, attachment.filename, error_reason(exc), level="WARNING",
        )
        return replace(block, status="read_failed", body="附件原件路径无效。"), None

    if attachment.kind == storage.KIND_IMAGE:
        return replace(block, body="图片原件保存在附件路径。"), None

    text, extract_error = attachment.text, attachment.extract_error
    update: tuple[str, str] | None = None

    if not text and not extract_error:
        try:
            data = await asyncio.to_thread(path.read_bytes)
        except OSError as exc:
            log_exception(exc,
                "附件读取失败 attachment_id={} filename={}；原因：{}", attachment.id, attachment.filename, error_reason(exc), level="WARNING",
            )
            return replace(block, status="read_failed", body="附件原件暂时不可读取。"), None

        try:
            text = await asyncio.to_thread(
                storage.extract_document_text,
                attachment.ext,
                data,
            )
            update = (text, "")
        except TimeoutExpired as exc:
            extract_error = "文档转换超时，请稍后重试"
            log_exception(exc,
                "文档转换超时 attachment_id={} filename={} timeout={}s；影响：本轮附件无文本预览",
                attachment.id, attachment.filename, storage.DEFAULT_DOC_EXTRACT_TIMEOUT, level="WARNING",
            )
        except Exception as exc:
            extract_error = f"文档解析失败（{type(exc).__name__}）"
            update = ("", extract_error)
            log_exception(exc,
                "文档提取失败 attachment_id={} filename={} reason={}",
                attachment.id,
                attachment.filename,
                error_reason(exc), level="WARNING",
            )

    if extract_error:
        return replace(
            block,
            status="extraction_failed",
            body=f"文档文本提取失败：{extract_error}",
        ), update

    if not text:
        return replace(
            block,
            status="empty",
            body="文档没有可提取的文本。",
        ), update

    if len(text) <= text_budget:
        return replace(block, body=text), update

    chunks = split_document(text)
    # 分块标题既是模型可搜索的锚点，也让无换行的长文本可分页读取。
    extracted = path.with_name(path.name + ".extracted.md")
    if not extracted.exists():
        indexed = "\n\n".join(f"### [C{chunk.chunk_id}] {chunk.heading}\n{chunk.body}" for chunk in chunks)
        await asyncio.to_thread(storage.write_atomic, extracted, indexed.encode("utf-8"))
    selected = select_chunks(chunks, question, text_budget)
    anchors = "、".join(f"[C{chunk.chunk_id}] {chunk.heading}" for chunk in selected)
    location = extracted.relative_to(conversation_root).as_posix()
    intro = f"全文 {len(text)} 字，{len(chunks)} 个片段。用 grep 定位章节、read_file 分段阅读 {location}。"
    excerpt = "\n".join(f"[C{chunk.chunk_id}] {chunk.body}" for chunk in selected)
    body = intro + "\n" + (f"相关章节：{anchors}\n{excerpt}")[:max(0, text_budget - len(intro) - 1)]
    return replace(block, body=body), update


async def prepare_attachments(
    session: AsyncSession,
    *,
    principal: ChatPrincipal,
    attachments: list[Attachment],
    question: str,
    cfg: AppSettings,
) -> list[AttachmentBlockInput]:
    """并发处理附件，数据库缓存由当前协程顺序回写。"""
    if not attachments:
        return []

    text_budget = cfg.chat.max_extract_chars // len(attachments)
    async with asyncio.TaskGroup() as group:
        tasks = [
            group.create_task(
                _prepare_attachment(
                    attachment,
                    principal=principal,
                    question=question,
                    text_budget=text_budget,
                )
            )
            for attachment in attachments
        ]

    prepared: list[AttachmentBlockInput] = []
    for attachment, task in zip(attachments, tasks, strict=True):
        block, update = task.result()
        if update is not None:
            attachment.text, attachment.extract_error = update
            session.add(attachment)
        prepared.append(block)
        logger.info(
            "附件准备完成 attachment_id={} filename={} kind={} status={} preview_chars={} cached={}",
            attachment.id, attachment.filename, attachment.kind, block.status, len(block.body),
            update is None and bool(attachment.text or attachment.extract_error),
        )

    await session.flush()
    return prepared
