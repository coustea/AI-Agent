"""学术 PDF 编写构造器：复用 ReportLab 提供 A4 页面、命名样式、表格与图片排版。

复用官方 PDF Skill 已确认可用的中文字体候选与 TrueType 嵌入方式；不引入额外 PDF 引擎。
调用方仍可用 ReportLab Flowable 扩展复杂内容，本模块只收敛高频且易错的默认版式。
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any, Sequence
from xml.sax.saxutils import escape

from PIL import Image
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_JUSTIFY, TA_LEFT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (
    Image as PdfImage,
    KeepTogether,
    PageBreak,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

FONT_NAME = "AcademicCJK"
PAGE_WIDTH, PAGE_HEIGHT = A4
# 默认页边距与 academic-document-style 的通用规范一致：左右 30/25 mm，上下 25 mm。
LEFT_MARGIN = 30 * mm
RIGHT_MARGIN = 25 * mm
TOP_MARGIN = 25 * mm
BOTTOM_MARGIN = 25 * mm
CONTENT_WIDTH = PAGE_WIDTH - LEFT_MARGIN - RIGHT_MARGIN
CONTENT_HEIGHT = PAGE_HEIGHT - TOP_MARGIN - BOTTOM_MARGIN
_TABLE_CELL_PADDING = 5.0
# 每列至少保留一个汉字宽加左右内边距，避免 ReportLab 单元格可用宽度为负。
_MIN_COLUMN_WIDTH = _TABLE_CELL_PADDING * 2 + 12.0
_CAPTION_RESERVE_PT = 36.0

# 候选顺序按平台排列：只保留可被 ReportLab 嵌入且覆盖拉丁与中文的 TrueType 字体。
_FONT_CANDIDATES = (
    Path("/System/Library/Fonts/STHeiti Medium.ttc"),
    Path("/System/Library/Fonts/Hiragino Sans GB.ttc"),
    Path("/System/Library/Fonts/Supplemental/Songti.ttc"),
    Path("/Library/Fonts/Arial Unicode.ttf"),
    Path("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc"),
    Path("/usr/share/fonts/truetype/arphic/uming.ttc"),
    Path("/usr/share/fonts/truetype/arphic/ukai.ttc"),
)
_FONT_REGISTERED = False


def register_fonts() -> str:
    """按候选顺序注册首个可嵌入的 TrueType 中文字体；失败时明确报错而非生成缺字 PDF。"""
    global _FONT_REGISTERED
    if _FONT_REGISTERED:
        return FONT_NAME
    failures: list[str] = []
    for path in _FONT_CANDIDATES:
        if not path.is_file():
            continue
        font_options = {"subfontIndex": 0} if path.suffix.lower() == ".ttc" else {}
        try:
            font = TTFont(FONT_NAME, str(path), **font_options)
        except Exception as exc:
            failures.append(f"{path.name}: {type(exc).__name__}")
            continue
        pdfmetrics.registerFont(font)
        # 允许 ReportLab 的粗体标签复用同一 CJK 字形，避免未注册的 Helvetica-Bold 遇到中文缺字。
        pdfmetrics.registerFontFamily(
            FONT_NAME, normal=FONT_NAME, bold=FONT_NAME, italic=FONT_NAME, boldItalic=FONT_NAME,
        )
        _FONT_REGISTERED = True
        return FONT_NAME
    detail = f"（尝试失败：{', '.join(failures)}）" if failures else ""
    raise RuntimeError(f"未找到可嵌入的中文 TrueType 字体，无法生成中文 PDF{detail}")


def build_styles() -> dict[str, ParagraphStyle]:
    """返回学术 PDF 默认段落样式表，调用方可只读复用或复制后覆盖个别属性。"""
    font = register_fonts()
    common = {"fontName": font, "wordWrap": "CJK"}
    return {
        "title": ParagraphStyle(
            "AcademicTitle", **common, fontSize=22, leading=30,
            alignment=TA_CENTER, spaceAfter=16,
        ),
        "h1": ParagraphStyle(
            "AcademicHeading1", **common, fontSize=16, leading=24,
            spaceBefore=14, spaceAfter=8, keepWithNext=1,
        ),
        "h2": ParagraphStyle(
            "AcademicHeading2", **common, fontSize=14, leading=21,
            spaceBefore=10, spaceAfter=6, keepWithNext=1,
        ),
        "h3": ParagraphStyle(
            "AcademicHeading3", **common, fontSize=12, leading=18,
            spaceBefore=8, spaceAfter=4, keepWithNext=1,
        ),
        "body": ParagraphStyle(
            "AcademicBody", **common, fontSize=12, leading=18,
            firstLineIndent=24, alignment=TA_JUSTIFY,
        ),
        "bullet": ParagraphStyle(
            "AcademicBullet", **common, fontSize=12, leading=18,
            leftIndent=18, firstLineIndent=0, alignment=TA_LEFT,
        ),
        "caption": ParagraphStyle(
            "AcademicCaption", **common, fontSize=10.5, leading=14,
            alignment=TA_CENTER, spaceBefore=3, spaceAfter=8,
        ),
    }


def paragraph(text: str, style: str = "body") -> Paragraph:
    """生成转义后的段落，保留换行并避免业务文本中的 HTML 元字符破坏 PDF 标记。"""
    styles = build_styles()
    selected = styles.get(style)
    if selected is None:
        raise ValueError(f"未知段落样式：{style}")
    return Paragraph(_markup(text), selected)


def bullets(items: Sequence[str]) -> list[Paragraph]:
    """生成项目符号段落列表；调用方以 `story.extend(...)` 放入正文。"""
    return [Paragraph(f"• {_markup(item)}", build_styles()["bullet"]) for item in items]


def spacer(height: float = 6) -> Spacer:
    """插入有界垂直间距，避免用大量空段落制造分页空白。"""
    return Spacer(1, max(0.0, float(height)))


def page_break() -> PageBreak:
    """生成显式分页符。"""
    return PageBreak()


def _markup(value: Any) -> str:
    """转义段落标记并保留换行；None 按空文本处理，避免表格渲染出字面量 None。"""
    text = "" if value is None else str(value)
    return escape(text).replace("\n", "<br/>")


def _display_units(value: Any) -> int:
    """按中日韩/全角字符占 2 单元估算表格列宽权重。"""
    units = 0
    for char in str("" if value is None else value):
        code = ord(char)
        wide = (
            0x1100 <= code <= 0x11FF or 0x2E80 <= code <= 0xA4CF
            or 0xAC00 <= code <= 0xD7AF or 0xF900 <= code <= 0xFAFF
            or 0xFE30 <= code <= 0xFE4F or 0xFF00 <= code <= 0xFFEF
        )
        units += 2 if wide else 1
    return units


def _column_widths(headers: Sequence[Any], rows: Sequence[Sequence[Any]], total: float) -> list[float]:
    """根据单元格内容长度为表格分配固定总宽，保证每列可读且总和等于版心宽。"""
    column_count = len(headers)
    if total / max(1, column_count) < _MIN_COLUMN_WIDTH:
        raise ValueError("表格列数过多，无法在版心内保留可读列宽；请拆分表格或减少列")
    weights = []
    for column, header in enumerate(headers):
        lengths = [_display_units(header)] + [_display_units(row[column]) for row in rows]
        weights.append(max(6.0, float(max(lengths, default=6))) + 2.0)
    total_weight = sum(weights)
    extra_width = total - column_count * _MIN_COLUMN_WIDTH
    return [
        _MIN_COLUMN_WIDTH + extra_width * weight / total_weight
        for weight in weights
    ]


def table(
    headers: Sequence[Any],
    rows: Sequence[Sequence[Any]],
    *,
    column_widths: Sequence[float] | None = None,
    font_size: float = 10.5,
) -> Table:
    """生成跨页重复表头、自动换行的原生表格；列宽默认按内容估算并约束在版心内。"""
    if not headers:
        raise ValueError("表格至少需要一列表头")
    column_count = len(headers)
    normalized_rows = [list(row) for row in rows]
    for index, row in enumerate(normalized_rows, 1):
        if len(row) != column_count:
            raise ValueError(f"表格第 {index} 行列数与表头不一致")
    if column_widths is None:
        widths = _column_widths(headers, normalized_rows, CONTENT_WIDTH)
    else:
        widths = [float(width) for width in column_widths]
        if len(widths) != column_count or any(
            not math.isfinite(width) or width <= 0 for width in widths
        ):
            raise ValueError("column_widths 必须是正数且与表头列数一致")
        if abs(sum(widths) - CONTENT_WIDTH) > 1.0:
            widths = [width * CONTENT_WIDTH / sum(widths) for width in widths]
        if min(widths) <= _TABLE_CELL_PADDING * 2:
            raise ValueError("column_widths 过窄，单元格内边距将超过列宽；请减少列数或加宽列")

    register_fonts()
    cell_style = ParagraphStyle(
        "AcademicTableCell", fontName=FONT_NAME, fontSize=font_size,
        leading=font_size * 1.4, wordWrap="CJK",
    )
    header_style = ParagraphStyle(
        "AcademicTableHeader", parent=cell_style, textColor=colors.white,
        alignment=TA_CENTER,
    )
    data = [
        [Paragraph(_markup(value), header_style) for value in headers],
        *[
            [Paragraph(_markup(value), cell_style) for value in row]
            for row in normalized_rows
        ],
    ]
    table_flowable = Table(data, colWidths=widths, repeatRows=1, hAlign="LEFT")
    table_flowable.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1F4E79")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#C7D0DA")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), _TABLE_CELL_PADDING),
        ("RIGHTPADDING", (0, 0), (-1, -1), _TABLE_CELL_PADDING),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F3F6F9")]),
    ]))
    return table_flowable


def image(
    image_path: str | Path,
    *,
    max_width: float = CONTENT_WIDTH,
    max_height: float | None = None,
    caption_text: str = "",
) -> Any:
    """按原始比例把图片约束在版心内；带图题时返回 KeepTogether，防止图题单独落到下一页。"""
    resolved = Path(image_path).resolve()
    with Image.open(resolved) as source:
        width_px, height_px = source.size
    if width_px <= 0 or height_px <= 0:
        raise ValueError("图片尺寸非法")
    # 高度上限默认取版心可用高度，带图注时预留图注空间，避免高图超过页面可用区。
    height_limit = CONTENT_HEIGHT - (_CAPTION_RESERVE_PT if caption_text else 0.0)
    if max_height is not None:
        height_limit = min(height_limit, float(max_height))
    if height_limit <= 0:
        raise ValueError("图片可用高度必须为正数")
    target_width = min(float(max_width), CONTENT_WIDTH)
    if target_width <= 0:
        raise ValueError("图片可用宽度必须为正数")
    target_height = target_width * height_px / width_px
    if target_height > height_limit:
        target_height = height_limit
        target_width = target_height * width_px / height_px
    if not (target_width > 0 and target_height > 0):
        raise ValueError("图片缩放后的尺寸必须为正数")
    flowable = PdfImage(str(resolved), width=target_width, height=target_height)
    flowable.hAlign = "CENTER"
    if not caption_text:
        return flowable
    return KeepTogether([flowable, spacer(4), paragraph(caption_text, "caption")])


def build_pdf(
    output_path: str | Path,
    story: Sequence[Any],
    *,
    title: str = "",
    author: str = "Mentorly",
    subject: str = "",
) -> Path:
    """使用统一 A4 页框、页脚页码与嵌入字体构建 PDF，返回生成文件的绝对路径。"""
    font = register_fonts()
    resolved = Path(output_path).resolve()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    document = SimpleDocTemplate(
        str(resolved),
        pagesize=A4,
        leftMargin=LEFT_MARGIN,
        rightMargin=RIGHT_MARGIN,
        topMargin=TOP_MARGIN,
        bottomMargin=BOTTOM_MARGIN,
        title=title,
        author=author,
        subject=subject,
    )

    def draw_footer(canvas: Any, doc: Any) -> None:
        """在底部边距绘制页码；使用已注册 CJK 字体，避免默认 Helvetica 漏字。"""
        canvas.saveState()
        canvas.setFont(font, 9)
        canvas.setFillColor(colors.HexColor("#52606D"))
        canvas.drawCentredString(PAGE_WIDTH / 2, 12 * mm, f"第 {doc.page} 页")
        canvas.restoreState()

    # 报告所有空 story 会生成空白 PDF；明确报错让调用方修正内容而不是交付空白文件。
    if not story:
        raise ValueError("PDF story 不能为空")
    document.build(list(story), onFirstPage=draw_footer, onLaterPages=draw_footer)
    return resolved
