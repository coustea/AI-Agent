"use strict";

/**
 * 学术 DOCX 编写构造器：集中固定页面、命名样式、表格宽度与图片适配规则。
 * 仅供文档生成脚本复用 docx-js 的底层能力，不实现业务内容，也不替代官方 docx Skill。
 */

const fs = require("node:fs");
const path = require("node:path");
const { readImageDimensions } = require("./image_dimensions.cjs");
const {
  AlignmentType,
  BorderStyle,
  Document,
  Footer,
  HeadingLevel,
  ImageRun,
  Packer,
  PageBreak,
  PageNumber,
  Paragraph,
  ShadingType,
  Table,
  TableCell,
  TableLayoutType,
  TableOfContents,
  TableRow,
  TextRun,
  VerticalAlign,
  WidthType,
} = require("docx");

// A4 页面以 DXA（twip）定义，与 references/general.md 的默认边距保持一致：上/下 25 mm，左 30 mm，右 25 mm。
const PAGE = Object.freeze({
  size: Object.freeze({ width: 11906, height: 16838 }),
  margin: Object.freeze({ top: 1417, right: 1417, bottom: 1417, left: 1701 }),
});
// 正文可用宽度由页面宽度减去左右边距得到，所有表格与图片都以此作为不可突破的宽度。
const CONTENT_WIDTH_TWIPS = PAGE.size.width - PAGE.margin.left - PAGE.margin.right;
// 正文可用高度由页面高度减去上下边距得到，避免长图跨页或超出 A4 版心。
const CONTENT_HEIGHT_TWIPS = PAGE.size.height - PAGE.margin.top - PAGE.margin.bottom;
// 图片题注约占半英寸，带题注时预留高度，避免题注和图片被挤到不同页。
const FIGURE_CAPTION_RESERVE_TWIPS = 720;
const BODY_INDENT_TWIPS = 480; // 小四正文两个中文字符的首行缩进（约 24 pt）。
const MIN_COLUMN_TWIPS = 480; // 最小列宽，防止自动分配出不可读的窄列。
const PX_PER_TWIP = 1 / 15; // 96 DPI 下 1 twip = 1/15 CSS px。

/** 构造器校验失败：输入超出版式容量时在写入文件前抛出。 */
class LayoutError extends Error {
  /** 保存可读的中文错误信息，调用方据此调整内容或版式。 */
  constructor(message) {
    super(message);
    this.name = "LayoutError";
  }
}

/** 计算字符串显示宽度：中日韩与全角字符按 2 个单元，其他按 1 个单元。 */
function displayUnits(value) {
  const text = String(value ?? "");
  let units = 0;
  for (const char of text) {
    units += /[\u1100-\u11ff\u2e80-\ua4cf\uac00-\ud7af\uf900-\ufaff\ufe30-\ufe4f\uff00-\uffef]/u.test(char) ? 2 : 1;
  }
  return units;
}

/** 递归合并样式对象：调用方只改指定属性时保留默认字体、字号和段落设置。 */
function mergeStyle(base = {}, overrides = {}) {
  const result = { ...base };
  for (const [key, value] of Object.entries(overrides || {})) {
    const current = result[key];
    const bothObjects = value && typeof value === "object" && !Array.isArray(value)
      && current && typeof current === "object" && !Array.isArray(current);
    result[key] = bothObjects ? mergeStyle(current, value) : value;
  }
  return result;
}

/** 合并并返回文档级命名样式，覆盖默认字体、标题层级、题注与正文行距。 */
function buildStyles(overrides = {}) {
  const bodyFont = { ascii: "Times New Roman", hAnsi: "Times New Roman", eastAsia: "宋体" };
  const headingFont = { ascii: "Arial", hAnsi: "Arial", eastAsia: "黑体" };
  const base = {
    default: {
      document: {
        run: { font: bodyFont, size: 24 },
        paragraph: { spacing: { line: 360, before: 0, after: 0 } },
      },
      title: {
        run: { font: headingFont, size: 44, bold: true },
        paragraph: { alignment: AlignmentType.CENTER, spacing: { before: 240, after: 240 }, keepNext: true },
      },
      heading1: {
        run: { font: headingFont, size: 32, bold: true },
        paragraph: { spacing: { before: 240, after: 120 }, keepNext: true },
      },
      heading2: {
        run: { font: headingFont, size: 28, bold: true },
        paragraph: { spacing: { before: 180, after: 80 }, keepNext: true },
      },
      heading3: {
        run: { font: headingFont, size: 24, bold: true },
        paragraph: { spacing: { before: 120, after: 60 }, keepNext: true },
      },
      caption: {
        run: { font: bodyFont, size: 21 },
        paragraph: { alignment: AlignmentType.CENTER, spacing: { before: 60, after: 120 } },
      },
      listParagraph: {
        run: { font: bodyFont, size: 24 },
        paragraph: { spacing: { line: 360, after: 0 } },
      },
    },
  };
  // 样式覆盖按属性递归合并，避免传入单个颜色或字号时丢掉默认段落与字体约束。
  for (const [name, value] of Object.entries(overrides || {})) {
    base.default[name] = mergeStyle(base.default[name] || {}, value);
  }
  return base;
}

/** 构造固定 A4 页面与默认边距的文档，注入命名样式、页脚页码与可选元数据。 */
function createDocument({
  title = "",
  subject = "",
  creator = "Mentorly",
  description = "",
  children = [],
  showPageNumber = true,
  footerText = "",
  styles = {},
} = {}) {
  if (!Array.isArray(children)) {
    throw new LayoutError("children 必须是 Paragraph/Table 等 docx 元素的数组");
  }
  const footerChildren = [];
  if (footerText) {
    footerChildren.push(new TextRun({ text: String(footerText), size: 21 }));
  }
  if (showPageNumber) {
    footerChildren.push(new TextRun({ children: ["第 ", PageNumber.CURRENT, " 页"], size: 21 }));
  }
  const section = {
    properties: {
      page: {
        // 表格与图片按 CONTENT_WIDTH_TWIPS 分配宽度，页面尺寸/边距必须保持统一；自定义模板走官方 Skill。
        size: { ...PAGE.size },
        margin: { ...PAGE.margin },
      },
    },
    children: children.length ? children : [new Paragraph("")],
  };
  if (footerChildren.length) {
    section.footers = {
      default: new Footer({
        children: [new Paragraph({ alignment: AlignmentType.CENTER, children: footerChildren })],
      }),
    };
  }
  return new Document({
    title,
    subject,
    creator,
    description,
    styles: buildStyles(styles),
    sections: [section],
  });
}

/** 生成标题段落；级别 1–3 对应内置 Heading 样式，确保目录与导航可识别。 */
function heading(text, level = 1, options = {}) {
  const levels = { 1: HeadingLevel.HEADING_1, 2: HeadingLevel.HEADING_2, 3: HeadingLevel.HEADING_3 };
  if (!levels[level]) {
    throw new LayoutError("标题级别只支持 1、2、3");
  }
  return new Paragraph({
    heading: levels[level],
    ...options,
    children: [new TextRun(String(text))],
  });
}

/** 生成正文段落；默认启用两个中文字符的首行缩进，可显式关闭用于模板封面或居中文字。 */
function paragraph(text, { indent = true, bold = false, alignment, keepNext = false, pageBreakBefore = false } = {}) {
  return new Paragraph({
    ...(indent ? { indent: { firstLine: BODY_INDENT_TWIPS } } : {}),
    ...(alignment ? { alignment } : {}),
    keepNext,
    pageBreakBefore,
    children: [new TextRun({ text: String(text), bold })],
  });
}

/** 生成项目符号列表；每项单独成段，避免把多个条目挤成一个段落。 */
function bullets(items, { level = 0 } = {}) {
  if (!Array.isArray(items)) {
    throw new LayoutError("bullets 需要字符串数组");
  }
  return items.map((item) => new Paragraph({
    bullet: { level },
    children: [new TextRun(String(item))],
  }));
}

/** 生成 Word 目录域；标题使用真实 Heading 样式时，Word 更新域后会得到正确页码。 */
function toc(title = "目录", headingStyleRange = "1-3") {
  return new TableOfContents(title, { hyperlink: true, headingStyleRange });
}

/** 生成题注段落；应与图/表相邻放置，图片段落的 keepNext 由 figure 负责。 */
function caption(text) {
  return new Paragraph({
    style: "Caption",
    children: [new TextRun(String(text))],
  });
}

/** 将列宽权重归一化为总和恰好等于版心宽度的整数 twip 数组。 */
function allocateWidths(weights, total = CONTENT_WIDTH_TWIPS) {
  if (
    !Array.isArray(weights)
    || weights.length === 0
    || weights.some((value) => typeof value !== "number" || !Number.isFinite(value) || value <= 0)
  ) {
    throw new LayoutError("列宽权重必须是正数数组");
  }
  const totalWeight = weights.reduce((sum, value) => sum + value, 0);
  const widths = weights.map((value) => Math.floor((total * value) / totalWeight));
  const minimum = Math.min(MIN_COLUMN_TWIPS, Math.floor(total / weights.length));
  for (let index = 0; index < widths.length; index += 1) {
    widths[index] = Math.max(minimum, widths[index]);
  }
  // 取整和最小列宽都可能改变总和，统一从最宽列回收/补足，保证表格不超出版心。
  let difference = total - widths.reduce((sum, value) => sum + value, 0);
  if (difference > 0) {
    widths[widths.indexOf(Math.max(...widths))] += difference;
  } else {
    while (difference < 0) {
      const widest = widths.indexOf(Math.max(...widths));
      const reduce = Math.min(-difference, widths[widest] - minimum);
      if (reduce <= 0) {
        throw new LayoutError("列数过多，无法在版心内分配可读列宽");
      }
      widths[widest] -= reduce;
      difference += reduce;
    }
  }
  return widths;
}

/** 生成原生表格：固定列宽之和等于版心，表头重复，数据行禁止跨页拆分。 */
function table({ headers = [], rows = [], weights = null } = {}) {
  if (!Array.isArray(headers) || headers.length === 0) {
    throw new LayoutError("表格至少需要一列表头");
  }
  if (!Array.isArray(rows)) {
    throw new LayoutError("表格 rows 必须是二维数组");
  }
  for (const [index, row] of rows.entries()) {
    if (!Array.isArray(row) || row.length !== headers.length) {
      throw new LayoutError(`表格第 ${index + 1} 行列数与表头不一致`);
    }
  }
  if (weights !== null && (!Array.isArray(weights) || weights.length !== headers.length)) {
    // 权重数量不对会让 TableCell 拿到 undefined 宽度或生成多余网格列，必须在构造前拒绝。
    throw new LayoutError("表格 weights 数量必须与表头列数一致");
  }
  const estimated = headers.map((header, column) => {
    const cells = [header, ...rows.map((row) => row[column])];
    return Math.max(6, ...cells.map((value) => displayUnits(value))) + 4;
  });
  const widths = allocateWidths(weights ?? estimated);
  const border = { style: BorderStyle.SINGLE, size: 6, color: "808080" };
  const borders = {
    top: border,
    bottom: border,
    left: border,
    right: border,
    insideHorizontal: border,
    insideVertical: border,
  };
  const buildCells = (values, isHeader) => values.map((value, column) => new TableCell({
    width: { size: widths[column], type: WidthType.DXA },
    verticalAlign: VerticalAlign.CENTER,
    shading: isHeader ? { type: ShadingType.CLEAR, fill: "E8EDF2" } : undefined,
    children: String(value ?? "").split("\n").map((line) => new Paragraph({
      ...(isHeader ? { alignment: AlignmentType.CENTER } : {}),
      children: [new TextRun({ text: line, bold: isHeader })],
    })),
  }));
  const tableRows = [
    new TableRow({ tableHeader: true, cantSplit: true, children: buildCells(headers, true) }),
    ...rows.map((row) => new TableRow({
      cantSplit: true,
      children: buildCells(row, false),
    })),
  ];
  return new Table({
    width: { size: CONTENT_WIDTH_TWIPS, type: WidthType.DXA },
    columnWidths: widths,
    layout: TableLayoutType.FIXED,
    borders,
    rows: tableRows,
  });
}

/**
 * 生成等比缩放图片（及可选题注）段落数组，供调用方用展开运算符放入 children。
 * 宽度与高度（带题注时预留题注高度）都限制在版心内；题注紧跟图片并通过 keepNext 绑定。
 */
function figure({
  file,
  captionText = "",
  widthTwips = CONTENT_WIDTH_TWIPS,
  maxHeightTwips = null,
} = {}) {
  if (!file) {
    throw new LayoutError("figure 需要 file 图片路径");
  }
  const resolved = path.resolve(file);
  const data = fs.readFileSync(resolved);
  const dimensions = readImageDimensions(data);
  if (!dimensions || !dimensions.width || !dimensions.height) {
    throw new LayoutError(`无法读取图片尺寸：${file}，请使用 PNG/JPG/GIF/BMP`);
  }
  const type = String(dimensions.type).toLowerCase();
  if (!["png", "jpg", "gif", "bmp"].includes(type)) {
    throw new LayoutError(`图片格式 ${type} 不受支持，请先转换为 PNG/JPG`);
  }
  const boundedTwips = Math.min(Number(widthTwips), CONTENT_WIDTH_TWIPS);
  if (!(boundedTwips > 0)) {
    throw new LayoutError("图片 widthTwips 必须为正数");
  }
  // 像素必须是整数且 px 向上取整会超过版心；向下取整留出 1 px 余量，保证插入后不超过可用宽度。
  let widthPx = Math.floor(boundedTwips * PX_PER_TWIP);
  let heightPx = Math.floor(widthPx * (dimensions.height / dimensions.width));
  const resolvedMaxHeight = maxHeightTwips === null
    ? CONTENT_HEIGHT_TWIPS - (captionText ? FIGURE_CAPTION_RESERVE_TWIPS : 0)
    : Number(maxHeightTwips);
  if (!(resolvedMaxHeight > 0)) {
    throw new LayoutError("图片 maxHeightTwips 必须为正数");
  }
  if (heightPx > Math.floor(resolvedMaxHeight * PX_PER_TWIP)) {
    heightPx = Math.floor(resolvedMaxHeight * PX_PER_TWIP);
    widthPx = Math.floor(heightPx * (dimensions.width / dimensions.height));
  }
  if (!(widthPx > 0 && heightPx > 0)) {
    throw new LayoutError("图片缩放后的尺寸必须为正数");
  }
  const paragraphs = [
    new Paragraph({
      alignment: AlignmentType.CENTER,
      keepNext: Boolean(captionText),
      children: [new ImageRun({
        type,
        data,
        transformation: { width: widthPx, height: heightPx },
      })],
    }),
  ];
  if (captionText) {
    paragraphs.push(caption(captionText));
  }
  return paragraphs;
}

/** 生成独立分页段落；不要用连续空段落模拟分页。 */
function pageBreak() {
  return new Paragraph({ children: [new PageBreak()] });
}

/** 把已构造文档写入目标路径，写入前创建父目录，返回实际路径。 */
async function writeDocument(document, outputPath) {
  if (!outputPath) {
    throw new LayoutError("writeDocument 需要输出路径");
  }
  const resolved = path.resolve(outputPath);
  fs.mkdirSync(path.dirname(resolved), { recursive: true });
  const buffer = await Packer.toBuffer(document);
  fs.writeFileSync(resolved, buffer);
  return resolved;
}

module.exports = {
  AlignmentType,
  CONTENT_WIDTH_TWIPS,
  LayoutError,
  PAGE,
  buildStyles,
  bullets,
  caption,
  createDocument,
  figure,
  heading,
  pageBreak,
  paragraph,
  table,
  toc,
  writeDocument,
};
