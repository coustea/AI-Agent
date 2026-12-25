"""学术 XLSX 编写构造器：统一表头、数字格式、列宽估算、冻结与打印设置。

复用项目预装的 openpyxl；公式仍由调用方写入并使用官方 `scripts/recalc.py` 验证，
避免在本地缓存中伪造计算结果或把公式替换成静态数字。
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any, Mapping, Sequence

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.page import PageMargins
from openpyxl.worksheet.worksheet import Worksheet

_HEADER_FILL = "1F4E79"
_HEADER_TEXT = "FFFFFF"
_BORDER_COLOR = "C7D0DA"
_FONT_NAME = "Arial"
_MAX_COLUMN_WIDTH = 60


def _display_units(value: Any) -> int:
    """按中日韩/全角字符占 2 个宽度单元估算文本显示长度，其余字符占 1 个单元。"""
    text = "" if value is None else str(value)
    units = 0
    for char in text:
        code = ord(char)
        wide = (
            0x1100 <= code <= 0x11FF
            or 0x2E80 <= code <= 0xA4CF
            or 0xAC00 <= code <= 0xD7AF
            or 0xF900 <= code <= 0xFAFF
            or 0xFE30 <= code <= 0xFE4F
            or 0xFF00 <= code <= 0xFFEF
        )
        units += 2 if wide else 1
    return units


def _auto_column_widths(headers: Sequence[Any], rows: Sequence[Sequence[Any]], column_count: int) -> list[float]:
    """按表头与静态单元格内容估算列宽，超过上限时截断，避免单个长文本撑宽整张表。"""
    widths: list[float] = []
    for column in range(column_count):
        lengths = [_display_units(headers[column])]
        for row in rows:
            value = row[column]
            # 公式的结果宽度无法从公式文本推断，只使用显式列宽或默认值，避免误判。
            if isinstance(value, str) and value.startswith("="):
                continue
            lengths.append(_display_units(value))
        widths.append(min(_MAX_COLUMN_WIDTH, max(10.0, max(lengths, default=0) + 2)))
    return widths


def new_workbook(*, title: str = "", creator: str = "Mentorly") -> Workbook:
    """创建带文档属性的空工作簿；删除默认空白 sheet，由调用方显式添加工作表。"""
    workbook = Workbook()
    workbook.properties.title = title
    workbook.properties.creator = creator
    default_sheet = workbook.active
    if default_sheet is not None:
        workbook.remove(default_sheet)
    return workbook


def add_table_sheet(
    workbook: Workbook,
    title: str,
    headers: Sequence[Any],
    rows: Sequence[Sequence[Any]],
    *,
    number_formats: Mapping[int, str] | None = None,
    column_widths: Sequence[float] | None = None,
    landscape: bool | None = None,
    freeze_panes: str = "A2",
    wrap_text: bool = True,
) -> Worksheet:
    """添加统一格式的数据表工作表。

    Args:
        workbook: 通过 `new_workbook` 创建的工作簿。
        title: 工作表名；必须满足 Excel 31 字符和非法字符限制（由 openpyxl 校验）。
        headers: 表头值列表，决定列数。
        rows: 数据行二维数组；每行列数必须与表头一致。
        number_formats: 以 0 为起始下标的列号到 Excel number_format 的映射，只作用于数据单元格。
        column_widths: 显式列宽；省略时根据内容估算。
        landscape: 打印方向；省略时根据列数自动选择横向。
        freeze_panes: 冻结窗格位置，默认冻结首行。
        wrap_text: 数据单元格是否自动换行。
    Returns:
        已应用样式、冻结与打印设置的工作表。
    Raises:
        ValueError: 表头为空、行列数不一致或显式列宽非法。
    """
    if not headers:
        raise ValueError("工作表至少需要一列表头")
    column_count = len(headers)
    normalized_rows = [list(row) for row in rows]
    for index, row in enumerate(normalized_rows, 1):
        if len(row) != column_count:
            raise ValueError(f"第 {index} 行列数 {len(row)} 与表头列数 {column_count} 不一致")
    if column_widths is not None:
        if len(column_widths) != column_count:
            raise ValueError("column_widths 数量必须与表头列数一致")
        widths = [float(width) for width in column_widths]
        if any(not math.isfinite(width) or width <= 0 or width > 255 for width in widths):
            raise ValueError("column_widths 必须是 0–255 之间的正数")
    else:
        widths = _auto_column_widths(headers, normalized_rows, column_count)
    formats = dict(number_formats or {})
    invalid_columns = [column for column in formats if not 0 <= column < column_count]
    if invalid_columns:
        raise ValueError(f"number_formats 列号越界：{invalid_columns}")

    worksheet = workbook.create_sheet(title=title)
    thin = Side(style="thin", color=_BORDER_COLOR)
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    header_fill = PatternFill("solid", fgColor=_HEADER_FILL)

    for column, header in enumerate(headers, 1):
        cell = worksheet.cell(row=1, column=column, value=header)
        cell.font = Font(name=_FONT_NAME, bold=True, color=_HEADER_TEXT, size=11)
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = border
    # 表头开启换行后按实际列宽估算行数，避免固定 24pt 裁掉多行长表头。
    header_lines = max(
        1,
        *(
            math.ceil(_display_units(header) / max(1.0, widths[column]))
            for column, header in enumerate(headers)
        ),
    )
    worksheet.row_dimensions[1].height = max(24.0, header_lines * 15.0 + 6.0)

    for row_index, row in enumerate(normalized_rows, 2):
        for column_index, value in enumerate(row):
            cell = worksheet.cell(row=row_index, column=column_index + 1, value=value)
            cell.font = Font(name=_FONT_NAME, size=11)
            cell.alignment = Alignment(vertical="top", wrap_text=wrap_text)
            cell.border = border
            number_format = formats.get(column_index)
            if number_format:
                cell.number_format = number_format

    for column, width in enumerate(widths, 1):
        worksheet.column_dimensions[get_column_letter(column)].width = width

    if freeze_panes:
        worksheet.freeze_panes = freeze_panes
    last_row = max(1, len(normalized_rows) + 1)
    last_column = get_column_letter(column_count)
    if normalized_rows:
        worksheet.auto_filter.ref = f"A1:{last_column}{last_row}"

    # 打印时只设置表头重复、区域、方向与页边距；不默认强制缩放整张表，避免文字被压到不可读。
    worksheet.print_title_rows = "1:1"
    worksheet.print_area = f"A1:{last_column}{last_row}"
    worksheet.page_setup.orientation = "landscape" if (landscape if landscape is not None else column_count >= 6) else "portrait"
    worksheet.page_margins = PageMargins(left=0.5, right=0.5, top=0.6, bottom=0.6, header=0.3, footer=0.3)
    return worksheet


def write_workbook(workbook: Workbook, output_path: str | Path) -> Path:
    """保存工作簿到目标路径，自动创建父目录并返回解析后的路径。"""
    resolved = Path(output_path).resolve()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(resolved)
    return resolved
