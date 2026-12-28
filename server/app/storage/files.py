"""附件格式注册、原件存储和文档文本提取。"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

import fitz
import openpyxl
from docx import Document as DocxDocument
from docx.table import Table
from pptx import Presentation

from app.core.logger import error_reason, log_exception
from app.storage.workspace import write_atomic

KIND_PDF = "pdf"
KIND_IMAGE = "image"
_DEFAULT_DOC_EXTRACT_TIMEOUT = 30.0


class InvalidUploadError(ValueError):
    """附件格式或大小不符合要求。"""


@dataclass(frozen=True)
class AttachmentFormat:
    """一种附件扩展名对应的类别与文本提取器。"""

    kind: str
    extractor: Callable[[bytes, Path | None, float], str] | None = None


def _decode_text(data: bytes, _temp_dir: Path | None = None, _timeout: float = 0.0) -> str:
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


def _extract_pdf(data: bytes, _temp_dir: Path | None = None, _timeout: float = 0.0) -> str:
    """提取 PDF 每页文本内容。"""
    with fitz.open(stream=data, filetype="pdf") as document:
        pages = [
            f"## [第 {number} 页]\n{text}"
            for number, page in enumerate(document, start=1)
            if (text := page.get_text("text").strip())
        ]
    return "\n\n".join(pages)


def _extract_docx(data: bytes, _temp_dir: Path | None = None, _timeout: float = 0.0) -> str:
    """提取 DOCX 段落、标题与表格文本。"""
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
            lines.append("#" * level + " " + text)
        else:
            lines.append(text)
    return "\n".join(lines)


def _extract_doc(data: bytes, temp_dir: Path | None, timeout: float) -> str:
    """通过 textutil 或 antiword 转换旧版 DOC 文本。"""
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


def _extract_xlsx(data: bytes, _temp_dir: Path | None = None, _timeout: float = 0.0) -> str:
    """提取 XLSX 工作簿中各工作表名称与可见单元格文本/公式。"""
    workbook = openpyxl.load_workbook(BytesIO(data), data_only=False, read_only=True)
    try:
        sections: list[str] = []
        for sheet in workbook.worksheets:
            rows: list[str] = []
            for row in sheet.iter_rows(values_only=True):
                values = ["" if value is None else str(value) for value in row]
                if any(value.strip() for value in values):
                    rows.append(" | ".join(values))
            if rows:
                sections.append(f"## [工作表 {sheet.title}]\n" + "\n".join(rows))
        return "\n\n".join(sections)
    finally:
        workbook.close()


def _extract_pptx(data: bytes, _temp_dir: Path | None = None, _timeout: float = 0.0) -> str:
    """提取 PPTX 每页文本、表格与备注内容。"""
    presentation = Presentation(BytesIO(data))
    sections: list[str] = []
    for index, slide in enumerate(presentation.slides, start=1):
        lines: list[str] = []
        for shape in slide.shapes:
            if getattr(shape, "has_table", False):
                for row in shape.table.rows:
                    cells = [cell.text.strip() for cell in row.cells]
                    if any(cells):
                        lines.append(" | ".join(cells))
                continue
            if getattr(shape, "has_text_frame", False):
                text = shape.text.strip()
                if text:
                    lines.append(text)
        if slide.has_notes_slide:
            notes = slide.notes_slide.notes_text_frame.text.strip()
            if notes:
                lines.append(f"备注：{notes}")
        if lines:
            sections.append(f"## [第 {index} 页]\n" + "\n".join(lines))
    return "\n\n".join(sections)


_TEXT_EXTS = (
    ".txt", ".md", ".log", ".csv", ".json", ".yaml", ".yml",
    ".toml", ".ini", ".xml", ".py", ".go", ".js", ".ts", ".sql",
)
_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".gif")
_ATTACHMENT_FORMATS: dict[str, AttachmentFormat] = {
    **{ext: AttachmentFormat("text", _decode_text) for ext in _TEXT_EXTS},
    **{ext: AttachmentFormat(KIND_IMAGE) for ext in _IMAGE_EXTS},
    ".doc": AttachmentFormat("doc", _extract_doc),
    ".docx": AttachmentFormat("docx", _extract_docx),
    ".pdf": AttachmentFormat(KIND_PDF, _extract_pdf),
    ".xlsx": AttachmentFormat("xlsx", _extract_xlsx),
    ".pptx": AttachmentFormat("pptx", _extract_pptx),
}
SUPPORTED_EXTS = frozenset(_ATTACHMENT_FORMATS)


def get_attachment_kind(ext: str) -> str:
    """按扩展名确定附件类别。"""
    attachment_format = _ATTACHMENT_FORMATS.get(ext.lower())
    return attachment_format.kind if attachment_format is not None else "unknown"


def sanitize_filename(name: str) -> str:
    """清理展示文件名，不将用户文件名用作物理路径。"""
    name = name.strip().replace("\\", "/")
    cleaned = Path(name).name.replace("\x00", "")
    return cleaned[:120] if cleaned and cleaned not in {".", ".."} else "attachment"


def extract_document_text(
    ext: str, data: bytes, *, temp_dir: Path | None = None, timeout: float = _DEFAULT_DOC_EXTRACT_TIMEOUT,
) -> str:
    """按注册格式提取文本、PDF、DOCX、DOC、XLSX、PPTX 内容。"""
    attachment_format = _ATTACHMENT_FORMATS.get(ext.lower())
    if attachment_format is None:
        raise InvalidUploadError(f"不支持的文档格式：{ext}")
    if attachment_format.extractor is None:
        raise InvalidUploadError(f"该附件格式没有文本提取器：{ext}")
    return attachment_format.extractor(data, temp_dir, timeout)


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
    """按注册格式分派附件类型并限制字节上限，返回规范化扩展名。"""
    ext = Path(filename).suffix.lower()
    if ext not in SUPPORTED_EXTS:
        raise InvalidUploadError(
            f"不支持的文件类型 {ext!r}，支持：{', '.join(sorted(SUPPORTED_EXTS))}"
        )
    if len(data) > max_bytes:
        limit_text = f"{max_bytes >> 20} MB" if max_bytes >= (1 << 20) else f"{max_bytes} B"
        raise InvalidUploadError(f"附件超过大小上限 {limit_text}")
    return ext
