"""提问期附件预处理：保留图片原件引用，统一提取和检索文档文字。"""

from __future__ import annotations

import asyncio
import math
import re
from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path
from subprocess import TimeoutExpired

from loguru import logger
from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator
from sqlmodel.ext.asyncio.session import AsyncSession

from app.chat.attachments import storage
from app.chat.middleware.tokens import AuxiliaryModelTokens
from app.chat.model import RETRY_ERRORS, build_chat_model, configure_model_thinking
from app.chat.prompt import AttachmentBlockInput, build_doc_planner_messages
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


class SearchPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    keywords: tuple[str, ...] = Field(max_length=8)
    chunk_ids: tuple[StrictInt, ...] = Field(max_length=6)

    @field_validator("keywords")
    @classmethod
    def clean_keywords(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(dict.fromkeys(value.strip() for value in values if value.strip()))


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


def build_document_map(chunks: list[DocumentChunk], max_chars: int = 3200) -> str:
    lines: list[str] = []
    used = 0

    for chunk in chunks:
        preview = re.sub(r"\s+", " ", chunk.body)[:80]
        line = f"[C{chunk.chunk_id}] {chunk.heading} — {preview}"
        if used + len(line) > max_chars:
            lines.append(f"…（共 {len(chunks)} 个片段）")
            break
        lines.append(line)
        used += len(line) + 1

    return "\n".join(lines)


def _fallback_keywords(question: str) -> tuple[str, ...]:
    parts = [
        part.strip().lower()
        for part in re.split(r"[\s，。！？；、,.!?;:]+", question)
        if part.strip()
    ]
    keywords: list[str] = []
    for part in parts:
        if re.fullmatch(r"[\u4e00-\u9fff]+", part) and len(part) > 2:
            keywords.extend(part[index:index + 2] for index in range(len(part) - 1))
        else:
            keywords.append(part)
    return tuple(dict.fromkeys(keywords))[:8]


async def plan_document_search(
    cfg: AppSettings,
    *,
    filename: str,
    question: str,
    doc_map: str,
    chunk_count: int,
) -> SearchPlan:
    """按配置获取规划模型生成文档关键词，失败时使用本地关键词。"""
    try:
        planner_model = build_chat_model(cfg)
        if planner_model is not None:
            planner_model = configure_model_thinking(
                planner_model,
                cfg,
                enable_thinking=cfg.agent.llm.planner_enable_thinking,
            )
            plan = await planner_model.with_structured_output(
                SearchPlan, method="function_calling"
            ).with_retry(
                retry_if_exception_type=RETRY_ERRORS,
                stop_after_attempt=cfg.agent.execution.model_retries + 1,
            ).ainvoke(
                build_doc_planner_messages(
                    filename=filename,
                    question=question,
                    doc_map=doc_map,
                ),
                config={"callbacks": [AuxiliaryModelTokens("doc_planner")]},
            )
            valid_ids = {
                int(value)
                for value in re.findall(r"^\[C(\d+)\]", doc_map, re.MULTILINE)
            }
            if (
                any(chunk_id not in valid_ids for chunk_id in plan.chunk_ids)
                or not plan.keywords and not plan.chunk_ids
            ):
                raise ValueError("文档检索规划无效")
            return plan
    except Exception as exc:
        log_exception(exc,
            "文档检索规划失败 filename={} reason={}，改用本地关键词",
            filename,
            error_reason(exc), level="WARNING",
        )

    return SearchPlan(
        keywords=_fallback_keywords(question),
        chunk_ids=(1,) if chunk_count <= 1 else (1, chunk_count),
    )


def select_chunks(
    chunks: list[DocumentChunk],
    plan: SearchPlan,
    budget_chars: int,
) -> list[DocumentChunk]:
    """用轻量 BM25 和规划章节权重选择片段。"""
    if not chunks:
        return []

    documents = [
        Counter(_tokenize(f"{chunk.heading}\n{chunk.body}"))
        for chunk in chunks
    ]
    lengths = [sum(counts.values()) for counts in documents]
    average_length = sum(lengths) / len(lengths) or 1
    terms = [term for keyword in plan.keywords for term in _tokenize(keyword)]
    document_frequency = Counter(
        term for term in set(terms)
        for counts in documents
        if counts.get(term, 0)
    )
    preferred = set(plan.chunk_ids)
    ranked: list[tuple[float, int]] = []

    for index, chunk in enumerate(chunks):
        counts = documents[index]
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
        content = f"{chunk.heading}\n{chunk.body}".lower()
        score += sum(3 for keyword in plan.keywords if keyword.lower() in content)
        if chunk.chunk_id in preferred:
            score += 6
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
    cfg: AppSettings,
    text_budget: int,
) -> tuple[AttachmentBlockInput, tuple[str, str] | None]:
    """准备当前附件的有界预览及按需阅读入口。"""
    block = AttachmentBlockInput(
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
        block = replace(block, path=str(path), stored=stored)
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
    doc_map = build_document_map(chunks)
    plan = await plan_document_search(
        cfg,
        filename=attachment.filename,
        question=question,
        doc_map=doc_map,
        chunk_count=len(chunks),
    )
    selected = select_chunks(chunks, plan, text_budget)
    anchors = "、".join(f"[C{chunk.chunk_id}] {chunk.heading}" for chunk in selected)
    location = extracted.relative_to(conversation_root).as_posix()
    intro = f"全文 {len(text)} 字，{len(chunks)} 个片段。用 grep 定位章节、read_file 分段阅读 {location}。"
    excerpt = "\n".join(f"[C{chunk.chunk_id}] {chunk.body}" for chunk in selected)
    body = intro + "\n" + (f"相关章节：{anchors}\n{excerpt}")[:text_budget]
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
                    cfg=cfg,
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
