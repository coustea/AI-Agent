"""共享文档文本处理：中英文检索词切分、标题感知分块与附件正文摘录。

附件和知识库共用正文分块，附件摘录使用本地词法排序。
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from app.storage.workspace import open_verified_regular

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+)$")
_KB_WORDS_RE = re.compile(r"b\+树|[a-z0-9_]+(?:\+\+|#)?|[\u4e00-\u9fff]+")
READ_PAGE_BYTES = 8 * 1024


def _tokenize(text: str) -> list[str]:
    """附件检索保留技术词，以及中文单字和相邻双字。"""
    tokens: list[str] = []
    for word in _KB_WORDS_RE.findall(text.lower().replace("b+ 树", "b+树")):
        if word[0].isascii():
            if len(word) > 1:
                tokens.append(word)
        else:
            tokens.extend(word)
            tokens.extend(word[index:index + 2] for index in range(len(word) - 1))
    return tokens


@dataclass(frozen=True)
class DocumentChunk:
    """带原文位置和小节标题的检索片段。"""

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
            lines = []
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


def read_document_excerpt(path: Path, question: str, budget: int) -> str:
    """在同一工作线程读取正文，按预算返回全文或相关片段。"""
    if budget <= 0:
        return ""
    with open_verified_regular(path) as (source, _info):
        text = source.read().decode("utf-8")
    if len(text) <= budget:
        return text
    selected = select_chunks(split_document(text), question, budget)
    return "\n\n".join(f"[C{chunk.chunk_id}] {chunk.heading}\n{chunk.body}" for chunk in selected)[:budget]


def read_document_page(path: Path, offset: int) -> tuple[str, int | None, int]:
    """按 UTF-8 字节游标读取一页完整字符，返回正文、下一页游标与总字节数。

    页大小固定为 ``READ_PAGE_BYTES``：既控制单次工具结果体积，又保证
    8 KiB 正文加纯文本头低于框架的 16,384 字符驱逐阈值。
    """
    if offset < 0:
        raise ValueError("续读位置不能为负数")
    with open_verified_regular(path) as (source, info):
        total_bytes = info.st_size
        if offset and offset >= total_bytes:
            raise ValueError("续读位置超出正文范围")
        source.seek(offset)
        data = source.read(READ_PAGE_BYTES + 1)
    # 偏移落在多字节字符中间时明确报错，避免后续解码错误误导为文件损坏。
    if offset and data and data[0] & 0xC0 == 0x80:
        raise ValueError("续读位置不是字符边界")
    if len(data) <= READ_PAGE_BYTES:
        return data.decode("utf-8"), None, total_bytes
    end = READ_PAGE_BYTES
    while end > 0 and data[end] & 0xC0 == 0x80:
        end -= 1
    if end == 0:
        raise ValueError("正文不是有效的 UTF-8 文本")
    return data[:end].decode("utf-8"), offset + end, total_bytes
