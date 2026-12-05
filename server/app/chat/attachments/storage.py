"""附件格式校验、原件存储和文档文本提取。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import mimetypes
import os
import shutil
import subprocess
import tempfile
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING
from zipfile import BadZipFile, ZipFile

import fitz
from docx import Document as DocxDocument
from docx.table import Table
from PIL import Image, UnidentifiedImageError

from app.chat.workspace import safe_join
from app.config import settings
from app.models import Attachment

if TYPE_CHECKING:
    from app.chat.messages import TurnImageState

KIND_DOC = "doc"
KIND_DOCX = "docx"
KIND_PDF = "pdf"
KIND_TEXT = "text"
KIND_IMAGE = "image"
KIND_UNKNOWN = "unknown"
DEFAULT_DOC_EXTRACT_TIMEOUT = 30.0

_TEXT_EXTS = {
    ".txt", ".md", ".log", ".csv", ".json", ".yaml", ".yml",
    ".toml", ".ini", ".xml", ".py", ".go", ".js", ".ts", ".sql",
}
_IMAGE_FORMATS = {
    ".png": "PNG",
    ".jpg": "JPEG",
    ".jpeg": "JPEG",
    ".webp": "WEBP",
    ".gif": "GIF",
}
_ATTACHMENT_KINDS = {
    **{ext: KIND_TEXT for ext in _TEXT_EXTS},
    **{ext: KIND_IMAGE for ext in _IMAGE_FORMATS},
    ".doc": KIND_DOC,
    ".docx": KIND_DOCX,
    ".pdf": KIND_PDF,
}
SUPPORTED_EXTS = frozenset(_ATTACHMENT_KINDS)


class InvalidUploadError(ValueError):
    """附件格式、大小或摘要校验失败。"""


def get_attachment_kind(ext: str) -> str:
    """按扩展名确定附件类别。"""
    return _ATTACHMENT_KINDS.get(ext.lower(), KIND_UNKNOWN)


def sanitize_filename(name: str) -> str:
    """清理展示文件名，不将用户文件名用作物理路径。"""
    name = name.strip().replace("\\", "/")
    cleaned = Path(name).name.replace("\x00", "")
    return cleaned[:120] if cleaned and cleaned not in {".", ".."} else "attachment"


def get_attachment_path(attachment: Attachment, workspace_dir: Path) -> Path:
    """解析当前会话内的附件原件路径。"""
    return safe_join(workspace_dir, attachment.stored)


def load_image_data_url(
    path: Path,
    *,
    mime: str | None = None,
    sha256: str | None = None,
    max_bytes: int | None = None,
    cache: TurnImageState | None = None,
) -> str:
    """统一读取本地图片原件并编码为 data URL，在有界单轮缓存内复用编码结果。"""
    resolved = path.resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"图片不存在: {resolved}")
    stat = resolved.stat()
    limit = settings.chat.max_attachment_bytes if max_bytes is None else max_bytes
    if stat.st_size <= 0 or stat.st_size > limit:
        raise ValueError("图片为空或超过配置的大小限制")
    resolved_mime = mime or mimetypes.guess_type(resolved.name)[0]
    if not resolved_mime or not resolved_mime.startswith("image/"):
        raise ValueError("目标文件不是支持的图片类型")
    cache_key = (str(resolved), stat.st_mtime_ns, stat.st_size, resolved_mime)
    if cache is not None and (cached := cache.encoded.get(cache_key)) is not None:
        digest, data_url = cached
        if sha256 is not None and digest != sha256:
            raise ValueError("图片原件 SHA-256 校验失败")
        return data_url
    data = resolved.read_bytes()
    if not data or len(data) > limit:
        raise ValueError("图片为空或超过配置的大小限制")
    digest = hashlib.sha256(data).hexdigest()
    if sha256 is not None and digest != sha256:
        raise ValueError("图片原件 SHA-256 校验失败")
    data_url = f"data:{resolved_mime};base64,{base64.b64encode(data).decode('ascii')}"
    if cache is not None:
        if len(cache.encoded) >= 16:
            cache.encoded.pop(next(iter(cache.encoded)), None)
        cache.encoded[cache_key] = (digest, data_url)
    return data_url


def _decode_text(data: bytes) -> str:
    """识别支持的文本编码并读取正文。"""
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            text = data.decode(encoding)
            if "\x00" in text:
                raise InvalidUploadError("文本文件包含二进制内容")
            return text.strip()
        except UnicodeDecodeError:
            continue
    raise InvalidUploadError("文本编码无法识别，请使用 UTF-8 或 GB18030")


def _validate_content(ext: str, data: bytes) -> None:
    """确认上传内容与声明的图片或文档格式一致。"""
    if ext in _IMAGE_FORMATS:
        try:
            with Image.open(BytesIO(data)) as image:
                if image.format != _IMAGE_FORMATS[ext]:
                    raise InvalidUploadError(f"图片内容与扩展名 {ext} 不匹配")
                image.verify()
        except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as exc:
            if isinstance(exc, InvalidUploadError):
                raise
            raise InvalidUploadError("图片文件损坏或格式不受支持") from exc
        return

    if ext == ".pdf":
        if b"%PDF-" not in data[:1024]:
            raise InvalidUploadError("文件内容不是有效的 PDF")
        try:
            with fitz.open(stream=data, filetype="pdf") as document:
                if document.page_count == 0:
                    raise InvalidUploadError("PDF 文件没有页面")
        except (fitz.FileDataError, fitz.EmptyFileError) as exc:
            raise InvalidUploadError("PDF 文件损坏或格式不正确") from exc
        return

    if ext == ".docx":
        try:
            with ZipFile(BytesIO(data)) as archive:
                if "word/document.xml" not in archive.namelist():
                    raise InvalidUploadError("文件内容不是有效的 DOCX")
        except BadZipFile as exc:
            raise InvalidUploadError("DOCX 文件损坏或格式不正确") from exc
        return

    if ext == ".doc":
        if not data.startswith(bytes.fromhex("D0CF11E0A1B11AE1")):
            raise InvalidUploadError("文件内容不是有效的 DOC")
        return

    if ext in _TEXT_EXTS:
        _decode_text(data)


def extract_document_text(
    ext: str, data: bytes, *, temp_dir: Path | None = None, timeout: float = DEFAULT_DOC_EXTRACT_TIMEOUT,
) -> str:
    """提取文本、PDF、DOCX 或 DOC 内容；DOC 外部转换使用默认或指定超时。"""
    ext = ext.lower()

    if ext in _TEXT_EXTS:
        return _decode_text(data)

    if ext == ".pdf":
        with fitz.open(stream=data, filetype="pdf") as document:
            pages = [
                f"## [第 {number} 页]\n{text}"
                for number, page in enumerate(document, start=1)
                if (text := page.get_text("text").strip())
            ]
        return "\n\n".join(pages)

    if ext == ".docx":
        document = DocxDocument(BytesIO(data))
        lines: list[str] = []
        for block in document.iter_inner_content():
            if isinstance(block, Table):
                for row in block.rows:
                    cells = [cell.text.strip() for cell in row.cells]
                    if any(cells):
                        lines.append(" | ".join(cells))
                continue

            text = block.text.strip()
            if not text:
                continue
            style = (block.style.name or "").lower() if block.style else ""
            if style.startswith("heading "):
                level = style.split()[-1]
                level = min(6, max(1, int(level))) if level.isdigit() else 2
                prefix = "#" * level
                lines.append(f"{prefix} {text}")
            else:
                lines.append(text)
        return "\n".join(lines)

    if ext == ".doc":
        if temp_dir is None:
            raise ValueError("DOC 转换需要会话临时目录")
        temp_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=temp_dir, suffix=".doc", delete=True) as tmp:
            tmp.write(data)
            tmp.flush()
            if converter := shutil.which("textutil"):
                command = [converter, "-convert", "txt", "-stdout", tmp.name]
            elif converter := shutil.which("antiword"):
                command = [converter, tmp.name]
            else:
                raise InvalidUploadError("缺少 DOC 转换工具，请转为 DOCX 或 PDF 后上传")
            result = subprocess.run(command, capture_output=True, text=True, timeout=timeout, check=True)
            return result.stdout.strip()

    raise InvalidUploadError(f"不支持的文档格式：{ext}")


def validate_upload(
    filename: str,
    data: bytes,
    sha256: str,
    *,
    max_bytes: int | None = None,
) -> str:
    """校验扩展名、大小、真实内容和客户端 SHA-256，返回规范化扩展名。"""
    ext = Path(filename).suffix.lower()
    if ext not in SUPPORTED_EXTS:
        raise InvalidUploadError(
            f"不支持的文件类型 {ext!r}，支持：{', '.join(sorted(SUPPORTED_EXTS))}"
        )

    limit = settings.chat.max_attachment_bytes if max_bytes is None else max_bytes
    if not data:
        raise InvalidUploadError("附件内容为空")
    if len(data) > limit:
        raise InvalidUploadError(f"附件超过大小上限 {limit >> 20} MB")
    if hashlib.sha256(data).hexdigest() != sha256:
        raise InvalidUploadError("附件 SHA-256 校验失败，请重新选择文件")

    _validate_content(ext, data)
    return ext


def original_matches(attachment: Attachment, workspace_dir: Path) -> bool:
    """去重命中前确认原件存在、大小和摘要均正确。"""
    try:
        path = get_attachment_path(attachment, workspace_dir)
        if not path.is_file() or path.stat().st_size != attachment.size:
            return False
        with path.open("rb") as file:
            return hashlib.file_digest(file, "sha256").hexdigest() == attachment.sha256
    except OSError:
        return False


def write_atomic(path: Path, data: bytes) -> None:
    """在目标目录原子发布原件或派生的只读文本。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".upload-", delete=False) as file:
            temporary = Path(file.name)
            file.write(data)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


async def write_original(attachment: Attachment, data: bytes, workspace_dir: Path) -> None:
    """在线程中原子写入；收到取消时等待写入结束再传播取消。"""
    task = asyncio.create_task(
        asyncio.to_thread(write_atomic, get_attachment_path(attachment, workspace_dir), data)
    )
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        await task
        raise
