"""附件类型分派、原件存储和文档文本提取。"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

import fitz
from docx import Document as DocxDocument
from docx.table import Table

from app.core.logger import error_reason, log_exception
from app.storage.workspace import write_atomic

KIND_PDF = "pdf"
KIND_IMAGE = "image"
_DEFAULT_DOC_EXTRACT_TIMEOUT = 30.0

_TEXT_EXTS = {
    ".txt", ".md", ".log", ".csv", ".json", ".yaml", ".yml",
    ".toml", ".ini", ".xml", ".py", ".go", ".js", ".ts", ".sql",
}
_ATTACHMENT_KINDS = {
    **{ext: "text" for ext in _TEXT_EXTS},
    **{ext: KIND_IMAGE for ext in (".png", ".jpg", ".jpeg", ".webp", ".gif")},
    ".doc": "doc",
    ".docx": "docx",
    ".pdf": KIND_PDF,
}
SUPPORTED_EXTS = frozenset(_ATTACHMENT_KINDS)


class InvalidUploadError(ValueError):
    """附件格式或大小不符合要求。"""


@dataclass(slots=True)
class AttachmentMeta:
    """仓储、Service、消息组装与 Agent 工具共用的附件元数据，不携带 ORM 会话与数据库对象。"""

    attachment_id: str
    filename: str
    kind: str
    mime: str
    stored: str
    sha256: str
    extracted_path: str | None = None
    text_length: int = 0
    extract_error: str | None = None


def get_attachment_kind(ext: str) -> str:
    """按扩展名确定附件类别。"""
    return _ATTACHMENT_KINDS.get(ext.lower(), "unknown")


def sanitize_filename(name: str) -> str:
    """清理展示文件名，不将用户文件名用作物理路径。"""
    name = name.strip().replace("\\", "/")
    cleaned = Path(name).name.replace("\x00", "")
    return cleaned[:120] if cleaned and cleaned not in {".", ".."} else "attachment"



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


def extract_document_text(
    ext: str, data: bytes, *, temp_dir: Path | None = None, timeout: float = _DEFAULT_DOC_EXTRACT_TIMEOUT,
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


def extract_document_to_file(
    *,
    ext: str,
    kind: str,
    data: bytes,
    dest_path: Path,
    temp_dir: Path,
    log_id: str = "",
) -> tuple[bool, int, str]:
    """提取文档全文并原子写入目标文件，返回 (是否产出文件, 字符数, 错误说明)，不耦合 ORM。"""
    if kind == KIND_IMAGE:
        return False, 0, ""
    try:
        text = extract_document_text(ext, data, temp_dir=temp_dir)
        if not text:
            return False, 0, ""
        write_atomic(dest_path, text.encode("utf-8"), private=True)
        return True, len(text), ""
    except Exception as exc:
        err = f"文档提取失败（{type(exc).__name__}）"
        log_exception(exc, "附件提取失败 attachment_id={}；原因：{}",
                      log_id, error_reason(exc), level="WARNING")
        return False, 0, err


def validate_upload(
    filename: str,
    data: bytes,
    *,
    max_bytes: int,
) -> str:
    """按扩展名分派附件类型并限制字节上限，返回规范化扩展名。"""
    ext = Path(filename).suffix.lower()
    if ext not in SUPPORTED_EXTS:
        raise InvalidUploadError(
            f"不支持的文件类型 {ext!r}，支持：{', '.join(sorted(SUPPORTED_EXTS))}"
        )

    if len(data) > max_bytes:
        limit_text = f"{max_bytes >> 20} MB" if max_bytes >= (1 << 20) else f"{max_bytes} B"
        raise InvalidUploadError(f"附件超过大小上限 {limit_text}")

    return ext
