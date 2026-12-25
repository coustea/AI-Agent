"""文档编写构造器与确定性版式检查的回归测试。"""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest
from docx import Document
from docx.shared import Inches
from openpyxl import load_workbook
from PIL import Image
from pptx import Presentation
from pptx.util import Inches as PptxInches

_SKILLS_DIR = Path(__file__).resolve().parents[1] / ".agents" / "skills"
_SCRIPTS_DIR = _SKILLS_DIR / "academic-document-style" / "scripts"


def _load_script_module(name: str) -> ModuleType:
    """按绝对路径加载 Skill 下的独立脚本，避免测试污染全局模块导入路径。"""
    path = _SCRIPTS_DIR / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"test_{name}", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载脚本模块：{path}")
    module = importlib.util.module_from_spec(spec)
    # dataclasses 在解析类型注解时会从 sys.modules 按模块名查找所属模块，必须先注册再执行。
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _write_test_png(path: Path, size: tuple[int, int] = (800, 450)) -> None:
    """生成尺寸可控的测试 PNG，避免依赖外部图片资源。"""
    image = Image.new("RGB", size, "white")
    image.save(path)


def _node_env(tmp_path: Path) -> dict[str, str]:
    """构造 Node 测试环境：推导全局 node_modules，允许从临时目录加载 Skill 构造器。"""
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node 运行时不可用，无法验证文档构造器")
    env = os.environ.copy()
    paths: list[str] = []
    global_modules = Path(node).resolve().parent.parent / "lib" / "node_modules"
    if global_modules.is_dir():
        paths.append(str(global_modules))
    project_modules = Path(__file__).resolve().parents[2] / "node_modules"
    if project_modules.is_dir():
        paths.append(str(project_modules))
    paths.extend(part for part in env.get("NODE_PATH", "").split(os.pathsep) if part)
    env["NODE_PATH"] = os.pathsep.join(dict.fromkeys(paths))
    env["SKILLS_DIR"] = str(_SKILLS_DIR)
    env["KIT_PATH"] = str(_SCRIPTS_DIR / "docx_kit.cjs")
    env["PPTX_KIT_PATH"] = str(_SCRIPTS_DIR / "pptx_kit.cjs")
    env["OUT_PATH"] = str(tmp_path / "generated")
    env["IMAGE_PATH"] = str(tmp_path / "figure.png")
    env["TALL_IMAGE_PATH"] = str(tmp_path / "tall.png")
    return env


def _run_node(script: str, env: dict[str, str], tmp_path: Path) -> subprocess.CompletedProcess[str]:
    """执行临时 Node 脚本并把工作目录限定在 pytest 临时目录。"""
    return subprocess.run(
        ["node", "-e", script],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_docx_kit_generates_valid_document_and_checker_catches_wide_image(tmp_path: Path) -> None:
    """DOCX 构造器校验列宽、样式与图片边界，版式检查能定位超出版心的图片。"""
    _write_test_png(tmp_path / "figure.png")
    _write_test_png(tmp_path / "tall.png", (400, 4000))
    env = _node_env(tmp_path)
    env["OUT_PATH"] = str(tmp_path / "report.docx")
    script = r"""
const kit = require(process.env.KIT_PATH);
const { readImageDimensions } = require(
  process.env.SKILLS_DIR + "/academic-document-style/scripts/image_dimensions.cjs"
);
(async () => {
  try {
    if (readImageDimensions(Buffer.from([0xff, 0xd8, 0xff, 0xff, 0xff, 0xff, 0xe0])) !== null) {
      process.exit(3);
    }
    const custom = kit.buildStyles({heading1: {run: {color: "FF0000"}}});
    if (
      custom.default.heading1.run.size !== 32
      || custom.default.heading1.run.color !== "FF0000"
      || custom.default.heading1.paragraph.keepNext !== true
    ) {
      process.exit(4);
    }
    console.log("DOCX_META_CHECK_OK");
  } catch (error) {
    console.error(error);
    process.exit(1);
  }
  try {
    kit.table({headers: ["项目", "状态"], rows: [["A", "通过"]], weights: [1]});
    process.exit(2);
  } catch (error) {
    if (error.name !== "LayoutError") throw error;
    console.log("DOCX_WEIGHTS_ERROR");
  }
  const doc = kit.createDocument({
    title: "构造器测试",
    children: [
      kit.heading("一、概述", 1),
      kit.paragraph("这是用于验证构造器的正文。"),
      kit.table({headers: ["项目", "说明", "状态"], rows: [["A", "内容", "通过"], ["B", "样例", "正常"]]}),
      ...kit.figure({file: process.env.IMAGE_PATH, captionText: "图 1 测试图"}),
      ...kit.figure({file: process.env.TALL_IMAGE_PATH, captionText: "图 2 长图"}),
      kit.caption("表 1 说明")
    ]
  });
  await kit.writeDocument(doc, process.env.OUT_PATH);
  console.log("DOCX_OK");
})().catch((error) => { console.error(error); process.exit(1); });
"""
    result = _run_node(script, env, tmp_path)
    assert result.returncode == 0, result.stderr
    assert "DOCX_META_CHECK_OK" in result.stdout
    assert "DOCX_WEIGHTS_ERROR" in result.stdout and "DOCX_OK" in result.stdout

    output = Path(env["OUT_PATH"])
    document = Document(output)
    assert len(document.tables) == 1
    assert len(document.inline_shapes) == 2
    assert document.paragraphs[0].style.name.startswith("Heading")
    section = document.sections[0]
    usable_width = int(section.page_width) - int(section.left_margin) - int(section.right_margin)
    usable_height = int(section.page_height) - int(section.top_margin) - int(section.bottom_margin)
    assert all(shape.width <= usable_width for shape in document.inline_shapes)
    assert all(shape.height <= usable_height for shape in document.inline_shapes)
    check_layout = _load_script_module("check_layout")
    issues = check_layout.check_file(output)
    assert not [issue for issue in issues if issue.level == "error"], issues

    bad = Document()
    bad_paragraph = bad.add_paragraph()
    bad_paragraph.add_run().add_picture(str(tmp_path / "figure.png"), width=Inches(10))
    bad_path = tmp_path / "bad_wide_image.docx"
    bad.save(bad_path)
    errors = check_layout.check_file(bad_path)
    assert any("超过可用版心" in issue.message for issue in errors if issue.level == "error"), errors

    bad_tall = Document()
    tall_paragraph = bad_tall.add_paragraph()
    tall_paragraph.add_run().add_picture(str(tmp_path / "tall.png"), height=Inches(10))
    bad_tall_path = tmp_path / "bad_tall_image.docx"
    bad_tall.save(bad_tall_path)
    errors = check_layout.check_file(bad_tall_path)
    assert any("超过可用版心高度" in issue.message for issue in errors if issue.level == "error"), errors


def test_pptx_kit_checks_capacity_and_checker_catches_out_of_bounds(tmp_path: Path) -> None:
    """PPTX 构造器拒绝超容量文本，版式检查能发现越界形状。"""
    _write_test_png(tmp_path / "figure.png")
    env = _node_env(tmp_path)
    env["OUT_PATH"] = str(tmp_path / "deck.pptx")
    script = r"""
const kit = require(process.env.PPTX_KIT_PATH);
(async () => {
  const pptx = kit.createPresentation({title: "构造器测试"});
  kit.addTitleSlide(pptx, {title: "测试演示", subtitle: "验证安全区", footer: "Mentorly"});
  kit.addContentSlide(pptx, {title: "内容页", bullets: ["第一条要点", "第二条要点"], body: "补充正文", notes: "备注"});
  kit.addTableSlide(pptx, {title: "数据表", rows: [["项目", "数值", "说明"], ["A", "12", "测试"], ["B", "34", "正常"]]});
  kit.addFigureSlide(pptx, {title: "图示", imagePath: process.env.IMAGE_PATH, caption: "图 1 测试图"});
  await kit.writePresentation(pptx, process.env.OUT_PATH);
  try {
    kit.assertTextFits("长".repeat(2000), 2, 0.5, {fontSize: 24});
    process.exit(2);
  } catch (error) {
    if (error.name !== "LayoutError") throw error;
    console.log("LAYOUT_ERROR");
  }
  const cover = kit.createPresentation();
  try {
    kit.addTitleSlide(cover, {title: "字".repeat(48)});
    process.exit(3);
  } catch (error) {
    if (error.name !== "LayoutError") throw error;
    console.log("TITLE_LAYOUT_ERROR");
  }
  if (cover.slides.length !== 0) process.exit(5);
  const content = kit.createPresentation();
  try {
    kit.addContentSlide(content, {
      title: "要点溢出",
      bullets: Array.from({length: 11}, (_, index) => `要点 ${index}`),
    });
    process.exit(4);
  } catch (error) {
    if (error.name !== "LayoutError") throw error;
    console.log("BULLET_LAYOUT_ERROR");
  }
  if (content.slides.length !== 0) process.exit(6);
  const invalidBullets = kit.createPresentation();
  try {
    kit.addContentSlide(invalidBullets, {title: "列表", bullets: "不是数组"});
    process.exit(7);
  } catch (error) {
    if (error.name !== "LayoutError") throw error;
  }
  if (invalidBullets.slides.length !== 0) process.exit(8);
  const objectCell = kit.createPresentation();
  try {
    kit.addTableSlide(objectCell, {title: "表格", rows: [["列", {text: "对象"}]]});
    process.exit(9);
  } catch (error) {
    if (error.name !== "LayoutError") throw error;
  }
  if (objectCell.slides.length !== 0) process.exit(10);
  console.log("PPTX_REJECTION_OK");
  console.log("PPTX_OK");
})().catch((error) => { console.error(error); process.exit(1); });
"""
    result = _run_node(script, env, tmp_path)
    assert result.returncode == 0, result.stderr
    assert "LAYOUT_ERROR" in result.stdout and "PPTX_OK" in result.stdout
    assert "TITLE_LAYOUT_ERROR" in result.stdout and "BULLET_LAYOUT_ERROR" in result.stdout
    assert "PPTX_REJECTION_OK" in result.stdout

    output = Path(env["OUT_PATH"])
    presentation = Presentation(output)
    assert len(presentation.slides) == 4
    check_layout = _load_script_module("check_layout")
    issues = check_layout.check_file(output)
    assert not [issue for issue in issues if issue.level == "error"], issues

    bad = Presentation()
    slide = bad.slides.add_slide(bad.slide_layouts[6])
    box = slide.shapes.add_textbox(PptxInches(12), PptxInches(7), PptxInches(3), PptxInches(1))
    box.text_frame.text = "越界文本"
    bad_path = tmp_path / "bad_bounds.pptx"
    bad.save(bad_path)
    errors = check_layout.check_file(bad_path)
    assert any("超出画布" in issue.message for issue in errors if issue.level == "error"), errors


def test_xlsx_kit_applies_table_formatting(tmp_path: Path) -> None:
    """XLSX 构造器统一表头、数字格式、列宽、冻结窗格与打印设置。"""
    xlsx_kit = _load_script_module("xlsx_kit")
    workbook = xlsx_kit.new_workbook(title="测试工作簿")
    worksheet = xlsx_kit.add_table_sheet(
        workbook,
        "数据",
        ["项目", "数值", "说明"],
        [["A", 12, "测试"], ["B", 34, "正常"]],
        number_formats={1: "0.00"},
    )
    output = xlsx_kit.write_workbook(workbook, tmp_path / "table.xlsx")
    loaded = load_workbook(output)
    sheet = loaded["数据"]
    assert sheet.freeze_panes == "A2"
    assert sheet["B2"].value == 12 and sheet["B2"].number_format == "0.00"
    assert sheet.auto_filter.ref == "A1:C3"
    assert sheet.print_title_rows == "$1:$1"
    assert sheet.column_dimensions["A"].width >= 10
    with pytest.raises(ValueError, match="列数"):
        xlsx_kit.add_table_sheet(workbook, "错误", ["A", "B"], [["只有一列"]])
    long_workbook = xlsx_kit.new_workbook()
    long_sheet = xlsx_kit.add_table_sheet(
        long_workbook, "长表头", ["这是一个需要换行的长表头"], [["值"]], column_widths=[10],
    )
    assert long_sheet.row_dimensions[1].height > 24
    with pytest.raises(ValueError, match="column_widths"):
        xlsx_kit.add_table_sheet(long_workbook, "错误列宽", ["A"], [["1"]], column_widths=[0])


def test_pdf_kit_and_checker_catch_out_of_page_text(tmp_path: Path) -> None:
    """PDF 构造器嵌入中文字体、约束图文容量并生成可检查文档，版式检查能报告字形越界。"""
    _write_test_png(tmp_path / "figure.png")
    _write_test_png(tmp_path / "tall.png", (400, 4000))
    pdf_kit = _load_script_module("pdf_kit")
    check_layout = _load_script_module("check_layout")
    story = [
        pdf_kit.paragraph("测试报告", "title"),
        pdf_kit.paragraph("一、概述", "h1"),
        pdf_kit.paragraph("这是中文正文，包含 English 与数字 2026。"),
        *pdf_kit.bullets(["条目一", "条目二"]),
        pdf_kit.table(["项目", "说明", "结果"], [["A", "测试内容", "通过"], ["B", "另一行", "正常"]]),
        pdf_kit.image(tmp_path / "figure.png", caption_text="图 1 测试图"),
    ]
    output = pdf_kit.build_pdf(tmp_path / "report.pdf", story, title="测试报告")
    issues = check_layout.check_file(output)
    assert not [issue for issue in issues if issue.level == "error"], issues

    tall = pdf_kit.image(tmp_path / "tall.png")
    assert tall.drawHeight <= pdf_kit.CONTENT_HEIGHT
    with pytest.raises(ValueError, match="列数过多"):
        pdf_kit.table([f"列 {index}" for index in range(40)], [["值"] * 40])

    import pdfplumber

    markup_pdf = pdf_kit.build_pdf(
        tmp_path / "markup.pdf",
        [pdf_kit.table(["列"], [[None], ["第一行\n第二行"]])],
    )
    with pdfplumber.open(output) as pdf:
        assert len(pdf.pages) == 1
        text = pdf.pages[0].extract_text() or ""
        assert "测试报告" in text and "中文正文" in text
        assert any("+" in char["fontname"] for char in pdf.pages[0].chars)
    with pdfplumber.open(markup_pdf) as pdf:
        markup_text = pdf.pages[0].extract_text() or ""
        assert "None" not in markup_text and "第一行" in markup_text and "第二行" in markup_text

    from reportlab.pdfgen import canvas

    bad_path = tmp_path / "bad_bounds.pdf"
    bad_canvas = canvas.Canvas(str(bad_path), pagesize=(200, 200))
    bad_canvas.drawString(190, 100, "overflow")
    bad_canvas.save()
    errors = check_layout.check_file(bad_path)
    assert any("超出页面边界" in issue.message for issue in errors if issue.level == "error"), errors
