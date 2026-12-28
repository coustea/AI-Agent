"""XLSX/PPTX 附件提取注册与文本缓存契约。"""

from __future__ import annotations

from io import BytesIO
from pathlib import Path

from openpyxl import Workbook
from pptx import Presentation
from pptx.util import Inches

from app.storage.files import (
    extract_document_text,
    extract_document_to_file,
    get_attachment_kind,
    validate_upload,
)


def _xlsx_bytes() -> bytes:
    """构造包含多工作表、公式与中文内容的测试工作簿。"""
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "成绩单"
    sheet.append(["姓名", "分数"])
    sheet.append(["张三", 95])
    sheet.append(["公式", "=B2*2"])
    second = workbook.create_sheet("备注")
    second.append(["说明", "期末汇总"])
    buffer = BytesIO()
    workbook.save(buffer)
    workbook.close()
    return buffer.getvalue()


def _pptx_bytes() -> bytes:
    """构造包含标题、正文、表格与演讲备注的测试演示文稿。"""
    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[5])
    assert slide.shapes.title is not None
    slide.shapes.title.text = "季度汇报"
    textbox = slide.shapes.add_textbox(Inches(1), Inches(2), Inches(5), Inches(1))
    assert textbox.text_frame is not None
    textbox.text_frame.text = "核心结论"
    notes = slide.notes_slide.notes_text_frame
    assert notes is not None
    notes.text = "演讲备注"

    table_slide = presentation.slides.add_slide(presentation.slide_layouts[6])
    table_shape = table_slide.shapes.add_table(2, 2, Inches(1), Inches(1), Inches(5), Inches(2))
    table = table_shape.table
    table.cell(0, 0).text = "指标"
    table.cell(0, 1).text = "数值"
    table.cell(1, 0).text = "增长"
    table.cell(1, 1).text = "8%"
    buffer = BytesIO()
    presentation.save(buffer)
    return buffer.getvalue()


def test_xlsx_extraction_and_cache(tmp_path: Path) -> None:
    """XLSX 按工作表提取可见文本与公式，并写入 UTF-8 提取缓存。"""
    data = _xlsx_bytes()
    assert validate_upload("成绩单.XLSX", data, max_bytes=10 << 20) == ".xlsx"
    assert get_attachment_kind(".XLSX") == "xlsx"
    text = extract_document_text(".xlsx", data)
    assert "## [工作表 成绩单]" in text and "姓名 | 分数" in text
    assert "张三 | 95" in text and "=B2*2" in text
    assert "## [工作表 备注]" in text and "说明 | 期末汇总" in text

    dest = tmp_path / "xlsx.md"
    written, length, error = extract_document_to_file(
        ext=".xlsx", kind="xlsx", data=data, dest_path=dest, temp_dir=tmp_path, log_id="xlsx",
    )
    assert written is True and error == ""
    assert length == len(text)
    assert dest.read_text(encoding="utf-8") == text


def test_pptx_extraction_and_cache(tmp_path: Path) -> None:
    """PPTX 按页提取标题、文本框、表格与备注，并写入提取缓存。"""
    data = _pptx_bytes()
    assert validate_upload("汇报.PPTX", data, max_bytes=10 << 20) == ".pptx"
    assert get_attachment_kind(".PPTX") == "pptx"
    text = extract_document_text(".pptx", data)
    assert "## [第 1 页]" in text and "季度汇报" in text and "核心结论" in text
    assert "备注：演讲备注" in text
    assert "## [第 2 页]" in text and "指标 | 数值" in text and "增长 | 8%" in text

    dest = tmp_path / "pptx.md"
    written, length, error = extract_document_to_file(
        ext=".pptx", kind="pptx", data=data, dest_path=dest, temp_dir=tmp_path, log_id="pptx",
    )
    assert written is True and error == ""
    assert length == len(text)
    assert dest.read_text(encoding="utf-8") == text
