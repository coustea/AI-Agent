"""确定性版式检查：检查 DOCX/PPTX/PDF 的几何越界、超宽表格/图片与明显版式问题。

只使用项目既有依赖 python-docx、python-pptx、pdfplumber，不调用任何模型。
检查结果分为阻断错误（error，退出码 1）与警告（warning，退出码 0）；
DOCX/PPTX 的完整渲染效果仍需结合官方转换命令与 PDF 检查确认。
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Literal

# Word 图片与绘图坐标使用 EMU；1 pt = 12700 EMU，这里允许 1 pt 的四舍五入误差。
_DOCX_TOLERANCE_EMU = 12_700
# python-docx 中 1 DXA（twip）= 635 EMU；表格网格宽度与页面可用宽度统一换算成 twip 比较。
_EMU_PER_TWIP = 635
# PDF 文本与页面边界允许 1.5 pt 的字体侧边距误差，避免斜体或字形包围盒轻微越界误报。
_PDF_TOLERANCE_PT = 1.5
# 单个文件最多输出 80 条问题，防止损坏文档产生巨量日志吞掉模型上下文。
_MAX_REPORTED_ISSUES = 80

IssueLevel = Literal["error", "warning"]


@dataclass(frozen=True)
class Issue:
    """一条带定位信息的版式检查结果。"""

    level: IssueLevel
    path: str
    location: str
    message: str


def _format_inches(emu: int) -> str:
    """把 EMU 转成便于阅读的英寸字符串。"""
    return f"{emu / 914_400:.2f} in"


def _format_points(value: float) -> str:
    """把 PDF point 值格式化为一位小数。"""
    return f"{value:.1f} pt"


def check_docx(path: Path) -> list[Issue]:
    """检查 DOCX 的页面可用宽度、表格网格、内嵌/浮动图片宽度与空段落占位。"""
    # 延迟导入使脚本在只检查 PDF/PPTX 时不加载 python-docx 的 XML 解析器。
    from docx import Document
    from docx.oxml.ns import qn

    issues: list[Issue] = []
    document = Document(str(path))
    sections = list(document.sections)
    usable_emu: list[int] = []
    usable_height_emu: list[int] = []
    for number, section in enumerate(sections, 1):
        if section.page_width is None or section.page_height is None:
            issues.append(Issue("error", str(path), f"第 {number} 节", "页面尺寸缺失"))
            continue
        if section.page_width <= 0 or section.page_height <= 0:
            issues.append(Issue("error", str(path), f"第 {number} 节", "页面尺寸必须为正数"))
            continue
        width = (
            int(section.page_width)
            - int(section.left_margin or 0)
            - int(section.right_margin or 0)
            - int(getattr(section, "gutter", 0) or 0)
        )
        height = (
            int(section.page_height)
            - int(section.top_margin or 0)
            - int(section.bottom_margin or 0)
        )
        if width <= 0:
            issues.append(Issue("error", str(path), f"第 {number} 节", "左右边距与装订线之和超过页面宽度"))
            continue
        if height <= 0:
            issues.append(Issue("error", str(path), f"第 {number} 节", "上下边距之和超过页面高度"))
            continue
        usable_emu.append(width)
        usable_height_emu.append(height)
    if not usable_emu:
        return issues

    # 多节混合方向时使用最宽的可用区域作为表格/图片上限，避免把横向页误报为越界。
    max_usable_emu = max(usable_emu)
    max_usable_twips = max_usable_emu // _EMU_PER_TWIP
    max_usable_height_emu = max(usable_height_emu)

    for index, table in enumerate(document.tables, 1):
        grid = table._tbl.tblGrid
        widths = []
        for column in grid.gridCol_lst if grid is not None else []:
            raw = column.get(qn("w:w"))
            if raw is None:
                continue
            try:
                widths.append(int(raw))
            except ValueError:
                issues.append(Issue("warning", str(path), f"表格 {index}", "列宽不是有效数字"))
        if not widths or not any(widths):
            issues.append(Issue("warning", str(path), f"表格 {index}", "未显式设置列宽，分页时可能超出版心"))
            continue
        indent_twips = 0
        tbl_pr = table._tbl.tblPr
        indent = tbl_pr.find(qn("w:tblInd")) if tbl_pr is not None else None
        raw_indent = indent.get(qn("w:w")) if indent is not None else None
        if raw_indent:
            try:
                indent_twips = max(0, int(raw_indent))
            except ValueError:
                issues.append(Issue("warning", str(path), f"表格 {index}", "表格缩进不是有效数字"))
        total = sum(widths) + indent_twips
        # 允许约 1 pt 的 DXA 舍入误差，超过即说明表格网格加缩进宽于可用版心。
        if total > max_usable_twips + 20:
            issues.append(Issue(
                "error", str(path), f"表格 {index}",
                f"表格列宽与缩进合计 {total} twip 超过可用版心 {max_usable_twips} twip",
            ))

    drawing_ns = "{http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing}"
    for index, extent in enumerate(document.element.body.iter(f"{drawing_ns}extent"), 1):
        raw_width = extent.get("cx")
        raw_height = extent.get("cy")
        if raw_width is None and raw_height is None:
            continue
        try:
            width = int(raw_width) if raw_width is not None else 0
            height = int(raw_height) if raw_height is not None else 0
        except ValueError:
            issues.append(Issue("warning", str(path), f"图形 {index}", "图形宽高不是有效数字"))
            continue
        if width > max_usable_emu + _DOCX_TOLERANCE_EMU:
            issues.append(Issue(
                "error", str(path), f"图形 {index}",
                f"图片/绘图宽度 {_format_inches(width)} 超过可用版心 {_format_inches(max_usable_emu)}",
            ))
        if height > max_usable_height_emu + _DOCX_TOLERANCE_EMU:
            issues.append(Issue(
                "error", str(path), f"图形 {index}",
                f"图片/绘图高度 {_format_inches(height)} 超过可用版心高度 {_format_inches(max_usable_height_emu)}",
            ))

    # 连续多个空白段落常被当作分页工具，容易造成不可控的大段空白；只报告，不阻断。
    blank_run = 0
    for paragraph in document.paragraphs:
        is_section_marker = paragraph._p.find(f".//{qn('w:sectPr')}") is not None
        has_drawing = paragraph._p.find(f".//{qn('w:drawing')}") is not None
        if not paragraph.text.strip() and not is_section_marker and not has_drawing:
            blank_run += 1
            if blank_run == 5:
                issues.append(Issue(
                    "warning", str(path), "正文",
                    "出现连续 5 个以上空白段落，建议使用分页符或段落间距替代空段落占位",
                ))
        else:
            blank_run = 0
    return issues


def _shape_bounds(shape: object) -> tuple[int, int, int, int] | None:
    """读取形状边界；组合/占位形状缺少坐标时返回 None。"""
    left = getattr(shape, "left", None)
    top = getattr(shape, "top", None)
    width = getattr(shape, "width", None)
    height = getattr(shape, "height", None)
    if None in (left, top, width, height):
        return None
    return int(left), int(top), int(width), int(height)


def _iter_text_frames(shape: object) -> Iterable[object]:
    """递归产出文本形状、表格与组合形状内的 text_frame，覆盖非顶层文本。"""
    text_frame = getattr(shape, "text_frame", None)
    if text_frame is not None:
        yield text_frame
    table = getattr(shape, "table", None)
    if table is not None:
        for row in table.rows:
            for cell in row.cells:
                yield cell.text_frame
    for child in getattr(shape, "shapes", ()) or ():
        yield from _iter_text_frames(child)


def check_pptx(path: Path) -> list[Issue]:
    """检查 PPTX 中顶层形状是否越出画布，并报告过小字号与文本框重叠风险。"""
    from pptx import Presentation

    issues: list[Issue] = []
    presentation = Presentation(str(path))
    slide_width = int(presentation.slide_width or 0)
    slide_height = int(presentation.slide_height or 0)
    if slide_width <= 0 or slide_height <= 0:
        return [Issue("error", str(path), "演示文稿", "幻灯片尺寸缺失或非法")]
    tolerance = 9_144  # 0.01 in；形状轻微越界通常是坐标舍入。
    min_font_pt = 10.0

    for slide_number, slide in enumerate(presentation.slides, 1):
        text_boxes: list[tuple[str, int, int, int, int]] = []
        for shape in slide.shapes:
            bounds = _shape_bounds(shape)
            name = str(getattr(shape, "name", "") or "形状")
            location = f"第 {slide_number} 页 / {name}"
            if bounds is None:
                continue
            left, top, width, height = bounds
            if (
                left < -tolerance
                or top < -tolerance
                or left + width > slide_width + tolerance
                or top + height > slide_height + tolerance
            ):
                issues.append(Issue(
                    "error", str(path), location,
                    "形状边界超出画布，请调整位置/尺寸或拆分内容",
                ))
            text_frames = list(_iter_text_frames(shape))
            if not text_frames or not any(str(frame.text).strip() for frame in text_frames):
                continue
            text_boxes.append((name, left, top, width, height))
            smallest: float | None = None
            for text_frame in text_frames:
                for paragraph in text_frame.paragraphs:
                    for run in paragraph.runs:
                        size = run.font.size
                        if size is not None and size.pt < min_font_pt:
                            smallest = size.pt if smallest is None else min(smallest, size.pt)
            if smallest is not None:
                issues.append(Issue(
                    "warning", str(path), location,
                    f"存在 {smallest:.1f} pt 小字号，检查是否影响投影或打印可读性",
                ))

        # 只比较都含文本的顶层形状（含组合/表格外框）；纯背景与图片不参与文本重叠比较。
        for first_index in range(len(text_boxes)):
            first_name, first_left, first_top, first_width, first_height = text_boxes[first_index]
            first_area = first_width * first_height
            for second_index in range(first_index + 1, len(text_boxes)):
                second_name, second_left, second_top, second_width, second_height = text_boxes[second_index]
                second_area = second_width * second_height
                overlap_width = min(first_left + first_width, second_left + second_width) - max(first_left, second_left)
                overlap_height = min(first_top + first_height, second_top + second_height) - max(first_top, second_top)
                if overlap_width <= 0 or overlap_height <= 0:
                    continue
                overlap = overlap_width * overlap_height
                smaller = min(first_area, second_area)
                if smaller > 0 and overlap / smaller >= 0.35:
                    issues.append(Issue(
                        "warning", str(path), f"第 {slide_number} 页",
                        f"文本框“{first_name}”与“{second_name}”重叠面积超过较小框的 35%",
                    ))
    return issues


def _overlap_ratio(first: tuple[float, float, float, float], second: tuple[float, float, float, float]) -> float:
    """计算两个矩形交叠面积占较小矩形面积的比例；无交叠返回 0。"""
    x0 = max(first[0], second[0])
    x1 = min(first[2], second[2])
    y0 = max(first[1], second[1])
    y1 = min(first[3], second[3])
    if x0 >= x1 or y0 >= y1:
        return 0.0
    smaller = min((first[2] - first[0]) * (first[3] - first[1]), (second[2] - second[0]) * (second[3] - second[1]))
    if smaller <= 0:
        return 0.0
    return ((x1 - x0) * (y1 - y0)) / smaller


def check_pdf(path: Path) -> list[Issue]:
    """检查 PDF 字形的页面越界、替换字符、空页、图片越界与明显文本行重叠。"""
    import pdfplumber

    issues: list[Issue] = []
    with pdfplumber.open(str(path)) as pdf:
        if not pdf.pages:
            return [Issue("error", str(path), "全文", "PDF 没有页面")]
        for page_number, page in enumerate(pdf.pages, 1):
            width = float(page.width)
            height = float(page.height)
            location = f"第 {page_number} 页"
            if width <= 0 or height <= 0:
                issues.append(Issue("error", str(path), location, "页面尺寸非法"))
                continue

            outside_chars = 0
            first_outside: tuple[float, float, float, float] | None = None
            for char in page.chars:
                if not str(char.get("text") or "").strip():
                    continue
                bbox = (
                    float(char.get("x0", 0)),
                    float(char.get("top", 0)),
                    float(char.get("x1", 0)),
                    float(char.get("bottom", 0)),
                )
                if (
                    bbox[0] < -_PDF_TOLERANCE_PT
                    or bbox[1] < -_PDF_TOLERANCE_PT
                    or bbox[2] > width + _PDF_TOLERANCE_PT
                    or bbox[3] > height + _PDF_TOLERANCE_PT
                ):
                    outside_chars += 1
                    if first_outside is None:
                        first_outside = bbox
            if outside_chars:
                issue_bbox = first_outside or (0.0, 0.0, 0.0, 0.0)
                issues.append(Issue(
                    "error", str(path), location,
                    f"{outside_chars} 个字形超出页面边界（首个包围盒 x={_format_points(issue_bbox[0])}, "
                    f"y={_format_points(issue_bbox[1])}），检查页边距、表格列宽或文本框高度",
                ))

            text = page.extract_text() or ""
            if "\ufffd" in text:
                issues.append(Issue(
                    "error", str(path), location,
                    "提取文本包含替换字符 U+FFFD，疑似缺字、乱码或字体映射错误",
                ))
            if (
                not text.strip()
                and not page.images
                and not page.rects
                and not page.lines
                and not page.curves
            ):
                issues.append(Issue("warning", str(path), location, "页面没有文本、图片或矢量图形，可能为非预期空白页"))

            for image in page.images:
                if (
                    float(image.get("x0", 0)) < -_PDF_TOLERANCE_PT
                    or float(image.get("top", 0)) < -_PDF_TOLERANCE_PT
                    or float(image.get("x1", 0)) > width + _PDF_TOLERANCE_PT
                    or float(image.get("bottom", 0)) > height + _PDF_TOLERANCE_PT
                ):
                    issues.append(Issue(
                        "warning", str(path), location,
                        "图片边界超出页面，若为有意出血请确认裁切安全区",
                    ))
                    break

            # 只比较纵向可能相交的相邻文本行，避免页面行数较多时退化为大量两两比较。
            lines = []
            for line in page.extract_text_lines():
                if not str(line.get("text") or "").strip():
                    continue
                lines.append((
                    float(line.get("x0", 0)), float(line.get("top", 0)),
                    float(line.get("x1", 0)), float(line.get("bottom", 0)),
                ))
            lines.sort(key=lambda item: (item[1], item[0]))
            reported = False
            for index, first in enumerate(lines):
                for second in lines[index + 1:]:
                    # 行按 top 排序；后续行起点已到达首行底部以下就不可能再与首行重叠。
                    if second[1] >= first[3] - 0.5:
                        break
                    if _overlap_ratio(first, second) >= 0.35:
                        issues.append(Issue(
                            "warning", str(path), location,
                            "文本行包围盒重叠超过较小行的 35%，检查文字重叠、表格串栏或隐藏文本层",
                        ))
                        reported = True
                        break
                if reported:
                    break
    return issues


def check_file(path: Path) -> list[Issue]:
    """按扩展名分派检查器；无法解析的文件返回阻断问题而不是抛出异常。"""
    suffix = path.suffix.lower()
    try:
        if suffix == ".docx":
            return check_docx(path)
        if suffix == ".pptx":
            return check_pptx(path)
        if suffix == ".pdf":
            return check_pdf(path)
        return [Issue("error", str(path), "文件", f"不支持检查的类型：{suffix or '无扩展名'}")]
    except Exception as exc:  # 损坏、加密或缺少依赖都不能被当作检查通过。
        return [Issue("error", str(path), "文件", f"读取或检查失败：{type(exc).__name__}: {exc}")]


def main(argv: Iterable[str] | None = None) -> int:
    """命令行入口：逐文件输出问题与统计，存在 error 时返回非零退出码。"""
    parser = argparse.ArgumentParser(description="确定性检查 DOCX/PPTX/PDF 的版式阻断问题")
    parser.add_argument("paths", nargs="+", help="要检查的文件路径；DOCX/PPTX 建议同时传入转换后的 PDF")
    args = parser.parse_args(list(argv) if argv is not None else None)

    issues: list[Issue] = []
    for raw in args.paths:
        path = Path(raw)
        if not path.is_file():
            issues.append(Issue("error", raw, "文件", "文件不存在或不是普通文件"))
            continue
        issues.extend(check_file(path))

    errors = [item for item in issues if item.level == "error"]
    warnings = [item for item in issues if item.level == "warning"]
    grouped: dict[str, list[Issue]] = {}
    for item in issues:
        grouped.setdefault(item.path, []).append(item)
    for path, path_issues in grouped.items():
        for item in path_issues[:_MAX_REPORTED_ISSUES]:
            label = "错误" if item.level == "error" else "警告"
            print(f"[{label}] {item.path} · {item.location}：{item.message}")
        if len(path_issues) > _MAX_REPORTED_ISSUES:
            print(f"{path}：其余 {len(path_issues) - _MAX_REPORTED_ISSUES} 条问题已省略")
    print(f"检查完成：{len(errors)} 个阻断错误，{len(warnings)} 个警告")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
