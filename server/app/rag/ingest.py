"""运行 python -m app.rag.ingest [path ...] 将公共语料或指定本地文档写入 Chroma。"""

from __future__ import annotations

import hashlib
import json
import sys
from collections.abc import Iterator
from itertools import batched
from pathlib import Path
from urllib.parse import quote

from app.config import config
from app.rag import store
from app.storage.files import KIND_IMAGE, SUPPORTED_EXTS, extract_document_text, get_attachment_kind
from app.storage.workspace import safe_join


def _strip_frontmatter(text: str) -> str:
    """剥离 Markdown 顶部 YAML Frontmatter，仅保留正文。"""
    if text.startswith("---\n") and "\n---\n" in text:
        return text.split("\n---\n", 1)[1]
    return text


def ingest_public() -> int:
    """按 manifest.json 读取公共语料，切分、嵌入并同步写入 Chroma，同步清理已移除旧片段。"""
    root = config.settings.knowledge_base_dir
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    index = store.collection()
    stale = set(index.get(where={"source_type": "public"}, include=[])["ids"])

    def _rows() -> Iterator[tuple[str, str, dict[str, str]]]:
        """遍历公共清单文档并产出待向量化的分块元组。"""
        for doc in manifest["documents"]:
            path = safe_join(root / "corpus", doc["path"])
            metadata = {
                "source_type": "public",
                "document_id": doc["doc_id"],
                "filename": doc["title"],
                "license": doc["license"],
                "url": f"https://github.com/{doc['source_repo']}/blob/{doc['commit']}/{quote(doc['source_path'])}",
            }
            body = _strip_frontmatter(path.read_text(encoding="utf-8"))
            for row in store.document_rows(body, metadata):
                stale.discard(row[0])
                yield row

    count = store.write_chunks(_rows())
    for ids in batched(stale, 500):
        index.delete(ids=list(ids))
    return count


def ingest_path(target: Path) -> int:
    """读取单个本地文件或目录下支持的文档，切分、嵌入并幂等写入公共知识库集合。"""
    resolved = target.expanduser().resolve()
    if not resolved.exists():
        raise FileNotFoundError(f"待入库路径不存在：{resolved}")

    files = (
        [resolved]
        if resolved.is_file()
        else sorted(p for p in resolved.rglob("*") if p.is_file() and not any(part.startswith(".") for part in p.parts))
    )
    index = store.collection()
    total = 0
    for file_path in files:
        ext = file_path.suffix.lower()
        if ext not in SUPPORTED_EXTS or get_attachment_kind(ext) == KIND_IMAGE:
            continue
        text = extract_document_text(ext, file_path.read_bytes(), temp_dir=config.settings.chroma_dir / ".temp")
        if ext == ".md":
            text = _strip_frontmatter(text)
        if not text.strip():
            continue

        doc_id = f"local-{hashlib.sha256(file_path.as_posix().encode('utf-8')).hexdigest()[:16]}"
        stale = set(index.get(
            where={"$and": [{"source_type": "public"}, {"document_id": doc_id}]},
            include=[],
        )["ids"])
        metadata = {
            "source_type": "public",
            "document_id": doc_id,
            "filename": file_path.name,
            "license": "",
            "url": "",
        }

        def _file_rows() -> Iterator[tuple[str, str, dict[str, str]]]:
            """产出单文件切分后的分块元组并从待清理集合中剔除有效片段。"""
            for row in store.document_rows(text, metadata):
                stale.discard(row[0])
                yield row

        total += store.write_chunks(_file_rows())
        for ids in batched(stale, 500):
            index.delete(ids=list(ids))
    return total


if __name__ == "__main__":
    if len(sys.argv) > 1:
        written = sum(ingest_path(Path(arg)) for arg in sys.argv[1:])
        print(f"本地文档入库完成，共 {written} 个片段。")
    else:
        print(f"公共语料入库完成，共 {ingest_public()} 个片段。")
