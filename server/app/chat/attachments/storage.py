"""校验并保存附件原件，提供保留页码与标题的文档提取函数供提问期调用。"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
from io import BytesIO
from pathlib import Path

import fitz
from docx import Document as DocxDocument
from PIL import Image, UnidentifiedImageError

from app.chat.workspace import UnsafePathError, safe_join
from app.config import settings
from app.models import Attachment

KIND_DOC = "doc"
KIND_DOCX = "docx"
KIND_PDF = "pdf"
KIND_TEXT = "text"
KIND_IMAGE = "image"
KIND_UNKNOWN = "unknown"


class InvalidUploadError(Exception):
    """附件后缀、空文件、大小超限或非法会话路径等上传校验异常（映射 HTTP 400）。"""


_ATTACHMENT_KINDS: dict[str, str] = {
    ".doc": KIND_DOC,
    ".docx": KIND_DOCX,
    ".pdf": KIND_PDF,
    ".md": KIND_TEXT,
    ".png": KIND_IMAGE,
    ".jpg": KIND_IMAGE,
    ".jpeg": KIND_IMAGE,
    ".webp": KIND_IMAGE,
    ".gif": KIND_IMAGE,
}
# 支持列表从同一份类型映射生成，避免上传校验与附件分类各维护一套扩展名。
SUPPORTED_EXTS: frozenset[str] = frozenset(_ATTACHMENT_KINDS)


def get_attachment_kind(ext: str) -> str:
    """将文件后缀归类为标准业务类型（`doc`/`docx`/`pdf`/`text`/`image`/`unknown`）。"""
    return _ATTACHMENT_KINDS.get(ext.lower(), KIND_UNKNOWN)


def sanitize_filename(name: str) -> str:
    """清洗客户端上传的原始展示文件名（剥离伪造路径前缀与空字节并限制长度）。"""
    cleaned = Path(name.strip()).name.replace("\x00", "")
    if not cleaned or cleaned in {".", ".."}:
        return "attachment"
    return cleaned[:120]


def get_attachment_path(attachment: Attachment, workspace_root: Path | None = None) -> Path:
    """通过零信任 `safe_join` 将附件相对存储路径解析为受控宿主机物理路径。"""
    root = (workspace_root or settings.chat_workspace_dir).resolve()
    return safe_join(root, attachment.stored)


def attachment_status(attachment: Attachment, workspace_root: Path | None = None) -> str:
    """实时核查附件原件存在性与文本解析状态，供提示词如实标注附件健康度。"""
    if attachment.ext.lower() not in SUPPORTED_EXTS:
        return "unsupported"
    try:
        path = get_attachment_path(attachment, workspace_root)
    except UnsafePathError:
        return "read_failed"
    if not path.exists():
        return "original_missing"
    if not path.is_file():
        return "read_failed"
    if attachment.extract_error:
        return "extraction_failed"
    return "available"


def extract_document_text(ext: str, data: bytes) -> str:
    """同步提取 `.md` / `.pdf` / `.docx` / `.doc` 的结构化 Markdown 文本。"""
    low = ext.lower()
    if low == ".md":
        return data.decode("utf-8", errors="replace").strip()

    if low == ".pdf":
        parts: list[str] = []
        with fitz.open(stream=data, filetype="pdf") as doc:
            # 将页码保留为 Markdown 标题，后续文档分块和检索可据此定位原始页面。
            for page_no, page in enumerate(doc, start=1):
                text = page.get_text("text").strip()
                if text:
                    parts.append(f"## [第 {page_no} 页]\n{text}")
        return "\n\n".join(parts).strip()

    if low == ".docx":
        doc = DocxDocument(BytesIO(data))
        lines: list[str] = []
        for p in doc.paragraphs:
            text = p.text.strip()
            if not text:
                continue
            style_name = (p.style.name or "").lower() if p.style else ""
            if style_name.startswith("heading "):
                # DOCX 标题样式转换为相同层级的 Markdown 标题，保留长文档的章节边界。
                tail = style_name.split()[-1]
                level = min(6, max(1, int(tail))) if tail.isdigit() else 2
                lines.append(f"{'#' * level} {text}")
            else:
                lines.append(text)
        for table in doc.tables:
            for row in table.rows:
                cells = [c.text.strip() for c in row.cells]
                if any(cells):
                    lines.append(" | ".join(cells))
        return "\n".join(lines).strip()

    if low == ".doc":
        with tempfile.NamedTemporaryFile(suffix=".doc", delete=True) as tmp:
            tmp.write(data)
            # 转换器从临时文件读取，先刷新缓冲区，避免读取到尚未完整写入的内容。
            tmp.flush()
            converter = shutil.which("textutil")
            if converter:
                command = [converter, "-convert", "txt", "-stdout", tmp.name]
            else:
                converter = shutil.which("antiword")
                if converter is None:
                    raise InvalidUploadError("缺少 DOC 转换工具，请转为 DOCX 或 PDF 后上传")
                command = [converter, tmp.name]
            res = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            if res.returncode != 0:
                raise InvalidUploadError("无法解析 DOC 文件，请转为 DOCX 后重试")
            return res.stdout.strip()

    raise InvalidUploadError(f"不支持的文档格式: {ext}")


def get_image_size(data: bytes) -> tuple[int | None, int | None]:
    """轻量读取图片像素尺寸（宽, 高），损坏或无法识别时返回 `(None, None)`。"""
    try:
        with Image.open(BytesIO(data)) as img:
            return int(img.width), int(img.height)
    except (UnidentifiedImageError, OSError, ValueError):
        return None, None


def validate_upload(
    filename: str, data: bytes, sha256: str, *, max_bytes: int | None = None
) -> str:
    """校验格式、大小及客户端摘要，返回已规范化的扩展名。"""
    ext = Path(filename).suffix.lower()
    if ext not in SUPPORTED_EXTS:
        allowed = ", ".join(sorted(SUPPORTED_EXTS))
        raise InvalidUploadError(f"不支持的文件类型 {ext!r}，支持：{allowed}")
    limit = max_bytes or settings.chat.max_attachment_bytes
    if not data:
        raise InvalidUploadError("附件内容为空")
    if len(data) > limit:
        raise InvalidUploadError(f"附件超过大小上限 {limit >> 20} MB")
    if not re.fullmatch(r"[0-9a-f]{64}", sha256) or hashlib.sha256(data).hexdigest() != sha256:
        raise InvalidUploadError("附件 SHA-256 校验失败，请重新选择文件")
    return ext


def original_matches(attachment: Attachment, workspace_root: Path) -> bool:
    """校验原件大小和实际摘要，丢失或损坏时不允许命中去重。"""
    path = get_attachment_path(attachment, workspace_root)
    try:
        if not path.is_file() or path.stat().st_size != attachment.size:
            return False
        with path.open("rb") as handle:
            return hashlib.file_digest(handle, "sha256").hexdigest() == attachment.sha256
    except FileNotFoundError:
        return False


def _write_original(attachment: Attachment, data: bytes, workspace_root: Path) -> None:
    """原子保存或恢复已校验原件，替换失败时保留原文件。"""
    path = get_attachment_path(attachment, workspace_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=path.parent, prefix=".upload-", delete=False
        ) as handle:
            temporary = Path(handle.name)
            handle.write(data)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


async def write_original(attachment: Attachment, data: bytes, workspace_root: Path) -> None:
    """等待原子写入结束后再传播取消，避免清理后后台线程又留下原件。"""
    task = asyncio.create_task(asyncio.to_thread(_write_original, attachment, data, workspace_root))
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        await task
        raise
