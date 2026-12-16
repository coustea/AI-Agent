"""按提问检索上传时提取的文档正文。"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+)$")
_KB_WORDS_RE = re.compile(r"b\+树|[a-z0-9_]+(?:\+\+|#)?|[\u4e00-\u9fff]+")
_QUESTION_STOP_RE = re.compile(r"请问|帮我|解释一下|为什么|是什么|什么是|怎么|如何|需要|有哪些")


def tokenize_search_terms(text: str, *, include_single_cjk: bool = False) -> list[str]:
    """统一中英文技术词切分（保留 B+树、C++、C#），并支持单字中文避免词法检索落空。"""
    tokens: list[str] = []
    for word in _KB_WORDS_RE.findall(text.lower().replace("b+ 树", "b+树")):
        if word[0].isascii():
            tokens.append(word)
        elif len(word) == 1:
            tokens.append(word)
        else:
            if include_single_cjk:
                tokens.extend(word)
            tokens.extend(word[index:index + 2] for index in range(len(word) - 1))
    return tokens


def extract_query_terms(query: str, *, limit: int = 20) -> set[str]:
    """清洗常见提问虚词并切分检索词元，供公共库与个人库共用。"""
    cleaned = _QUESTION_STOP_RE.sub(" ", query[:200])
    return set(list(dict.fromkeys(tokenize_search_terms(cleaned)))[:limit])


def extract_knowledge_chunks(text: str, *, chunk_chars: int = 800) -> list[DocumentChunk]:
    """按标题与段落切分知识库正文，剥离重复 Markdown 标题行与 [TOC] 占位块。"""
    chunks: list[DocumentChunk] = []
    for chunk in split_document(text, chunk_chars=chunk_chars):
        excerpt = re.sub(r"^#{1,6}\s+[^\n]+", "", chunk.body).strip()
        if not excerpt or excerpt == "[TOC]":
            continue
        chunks.append(DocumentChunk(len(chunks) + 1, chunk.heading, excerpt))
    return chunks


def _tokenize(text: str) -> list[str]:
    """切分文档正文检索词，中文同时保留单字和双字词。"""
    return [
        tok for tok in tokenize_search_terms(text, include_single_cjk=True)
        if not tok[0].isascii() or len(tok) > 1
    ]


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


def read_document_excerpt(path: Path, question: str, budget: int) -> str:
    """在同一工作线程读取正文，按预算返回全文或相关片段。"""
    if budget <= 0:
        return ""
    text = path.read_text(encoding="utf-8")
    if len(text) <= budget:
        return text
    selected = select_chunks(split_document(text), question, budget)
    return "\n\n".join(f"[C{chunk.chunk_id}] {chunk.heading}\n{chunk.body}" for chunk in selected)[:budget]
