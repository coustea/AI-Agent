"use strict";

/**
 * 学术 PPTX 编写构造器：固定 16:9 安全区、主题字号和内容容量预检。
 * 复用 pptxgenjs 生成可编辑文本、表格与图片；容量不足时在写文件前抛出 LayoutError，避免生成后逐页救火。
 */

const fs = require("node:fs");
const path = require("node:path");
const { readImageDimensions } = require("./image_dimensions.cjs");
const PptxGenJS = require("pptxgenjs");

const SLIDE = Object.freeze({
  width: 13.333,
  height: 7.5,
  margin: 0.55,
  titleTop: 0.42,
  titleHeight: 0.82,
  bodyTop: 1.5,
  bodyBottom: 6.95,
});
const CONTENT_WIDTH = SLIDE.width - SLIDE.margin * 2;
const CONTENT_HEIGHT = SLIDE.bodyBottom - SLIDE.bodyTop;
const THEME = Object.freeze({
  background: "FFFFFF",
  text: "1F2933",
  muted: "52606D",
  accent: "1F4E79",
  tableHeader: "1F4E79",
  tableStripe: "F3F6F9",
  fontFace: "Arial",
  titleSize: 30,
  headingSize: 28,
  subtitleSize: 20,
  bodySize: 22,
  smallSize: 14,
});
const IMAGE_MIME_TYPES = Object.freeze({
  png: "image/png",
  jpg: "image/jpeg",
  gif: "image/gif",
  bmp: "image/bmp",
});

/** 构造器校验失败：文本容量或图片尺寸超出版面时抛出。 */
class LayoutError extends Error {
  /** 保存可读错误信息，便于调用方定位并拆分内容。 */
  constructor(message) {
    super(message);
    this.name = "LayoutError";
  }
}

// 中日韩/全角字符按双宽估算，其他字符按约 0.56em 估算；容量校验宁可略严，不靠缩字号强塞内容。
const WIDE_CHAR_RE = /[\u1100-\u11ff\u2e80-\ua4cf\uac00-\ud7af\uf900-\ufaff\ufe30-\ufe4f\uff00-\uffef]/u;
// addContentSlide 的要点段后距（pt）；高度估算必须使用同一值，否则少量多行要点可能看似可放实际溢出。
const BULLET_PARAGRAPH_SPACING_PT = 8;

/** 计算字符串显示宽度：中日韩/全角字符按 2 个单元，其余按 1 个单元。 */
function displayUnits(value) {
  const text = String(value ?? "");
  let units = 0;
  for (const char of text) {
    units += WIDE_CHAR_RE.test(char) ? 2 : 1;
  }
  return units;
}

/**
 * 估算文本在指定宽度、字号与段后距下的高度（英寸），用于在生成前发现文字溢出。
 * 使用保守字符宽度估算：CJK 全角 1em，ASCII 约 0.56em；比精确字体测量更严格，避免靠缩小字号勉强塞入。
 */
function estimateTextHeight(
  text,
  widthIn,
  {
    fontSize = THEME.bodySize,
    lineSpacing = 1.25,
    marginIn = 0.08,
    bullet = false,
    paragraphSpacing = 0,
  } = {},
) {
  const rawText = String(text ?? "");
  const widthPt = Math.max(1, (widthIn - marginIn * 2 - (bullet ? 0.3 : 0)) * 72);
  let lines = 0;
  const rawLines = rawText.split("\n");
  for (const rawLine of rawLines) {
    let width = 0;
    let lineCount = 1;
    for (const char of rawLine) {
      const required = WIDE_CHAR_RE.test(char) ? fontSize : fontSize * 0.56;
      if (width > 0 && width + required > widthPt) {
        lineCount += 1;
        width = 0;
      }
      width += required;
    }
    lines += lineCount;
  }
  return (lines * fontSize * lineSpacing) / 72 + marginIn * 2 + (rawLines.length * paragraphSpacing) / 72;
}

/** 校验一段文本能否放进给定框；放不下时抛错并给出估算高度，驱动调用方拆页或精简。 */
function assertTextFits(text, widthIn, heightIn, options = {}) {
  const estimated = estimateTextHeight(text, widthIn, options);
  if (estimated > heightIn + 1e-6) {
    throw new LayoutError(
      `文本超出文本框：估算高度 ${estimated.toFixed(2)} in > 可用 ${heightIn.toFixed(2)} in；请拆分幻灯片或精简文字，不要缩小字号`,
    );
  }
  return estimated;
}

/** 创建 16:9 演示文稿并设置文档属性；调用方通过 add*Slide 写入统一主题内容。 */
function createPresentation({ title = "", subject = "", author = "Mentorly", company = "" } = {}) {
  const pptx = new PptxGenJS();
  pptx.layout = "LAYOUT_WIDE";
  pptx.title = title;
  pptx.subject = subject;
  pptx.author = author;
  pptx.company = company;
  return pptx;
}

/** 给新幻灯片设置白色背景，避免沿用默认主题颜色导致不同页不一致。 */
function newSlide(pptx) {
  const slide = pptx.addSlide();
  slide.background = { color: THEME.background };
  return slide;
}

/** 追加讲者备注；空文本不产生无意义备注框。 */
function addNotes(slide, notes) {
  if (notes && String(notes).trim()) {
    slide.addNotes(String(notes));
  }
  return slide;
}

/** 为每页添加统一的页码样式，位置在安全区底部。 */
function addPageNumber(slide, slideNumber, fontFace = THEME.fontFace) {
  slide.addText(String(slideNumber), {
    x: SLIDE.width - SLIDE.margin - 0.6,
    y: SLIDE.height - 0.42,
    w: 0.6,
    h: 0.24,
    fontFace,
    fontSize: 10,
    color: THEME.muted,
    align: "right",
    margin: 0,
  });
}

/** 校验并返回规范化标题文本，供创建幻灯片前验证，避免失败后留下半成品页。 */
function prepareSlideTitle(title) {
  const text = String(title ?? "").trim();
  if (!text) {
    throw new LayoutError("幻灯片标题不能为空");
  }
  assertTextFits(text, CONTENT_WIDTH, SLIDE.titleHeight, {
    fontSize: THEME.titleSize,
    lineSpacing: 1.15,
  });
  return text;
}

/** 写入已校验的标题栏，所有普通内容页由此获得一致边距和字号。 */
function writeSlideTitle(slide, title, fontFace = THEME.fontFace) {
  slide.addText(title, {
    x: SLIDE.margin,
    y: SLIDE.titleTop,
    w: CONTENT_WIDTH,
    h: SLIDE.titleHeight,
    fontFace,
    fontSize: THEME.titleSize,
    bold: true,
    color: THEME.text,
    valign: "middle",
    margin: 0,
    fit: "none",
  });
}

/** 添加封面页，标题与副标题均使用安全区内位置并进行容量预检。 */
function addTitleSlide(pptx, { title, subtitle = "", footer = "", fontFace = THEME.fontFace, notes = "" } = {}) {
  const titleText = String(title ?? "").trim();
  if (!titleText) {
    throw new LayoutError("封面标题不能为空");
  }
  // 封面标题使用比正文区更窄的 0.8 in 侧边距，容量校验必须复用真实文本框宽度。
  const titleWidth = SLIDE.width - 1.6;
  assertTextFits(titleText, titleWidth, 1.5, { fontSize: 36, lineSpacing: 1.15 });
  const subtitleText = String(subtitle ?? "").trim();
  const subtitleWidth = SLIDE.width - 1.8;
  if (subtitleText) {
    assertTextFits(subtitleText, subtitleWidth, 1.0, { fontSize: THEME.subtitleSize });
  }
  const slide = newSlide(pptx);
  slide.addText(titleText, {
    x: 0.8, y: 1.8, w: titleWidth, h: 1.5,
    fontFace, fontSize: 36, bold: true, color: THEME.text, align: "center", valign: "middle", margin: 0,
  });
  if (subtitleText) {
    slide.addText(subtitleText, {
      x: 0.9, y: 3.45, w: subtitleWidth, h: 1.0,
      fontFace, fontSize: THEME.subtitleSize, color: THEME.muted, align: "center", margin: 0,
    });
  }
  if (String(footer).trim()) {
    slide.addText(String(footer), {
      x: 0.9, y: 6.25, w: SLIDE.width - 1.8, h: 0.45,
      fontFace, fontSize: THEME.smallSize, color: THEME.muted, align: "center", margin: 0,
    });
  }
  addPageNumber(slide, pptx.slides.length, fontFace);
  return addNotes(slide, notes);
}

/** 添加章节分隔页，保持与封面相同的安全区与字号体系。 */
function addSectionSlide(pptx, { title, subtitle = "", fontFace = THEME.fontFace, notes = "" } = {}) {
  const titleText = String(title ?? "").trim();
  if (!titleText) {
    throw new LayoutError("章节标题不能为空");
  }
  assertTextFits(titleText, CONTENT_WIDTH, 1.2, { fontSize: THEME.headingSize, lineSpacing: 1.15 });
  const subtitleText = String(subtitle ?? "").trim();
  if (subtitleText) {
    assertTextFits(subtitleText, CONTENT_WIDTH, 0.9, { fontSize: THEME.subtitleSize });
  }
  const slide = newSlide(pptx);
  slide.addText(titleText, {
    x: SLIDE.margin, y: 2.35, w: CONTENT_WIDTH, h: 1.2,
    fontFace, fontSize: THEME.headingSize, bold: true, color: THEME.accent, valign: "middle", margin: 0,
  });
  if (subtitleText) {
    slide.addText(subtitleText, {
      x: SLIDE.margin, y: 3.7, w: CONTENT_WIDTH, h: 0.9,
      fontFace, fontSize: THEME.subtitleSize, color: THEME.muted, margin: 0,
    });
  }
  addPageNumber(slide, pptx.slides.length, fontFace);
  return addNotes(slide, notes);
}

/** 添加标准内容页；bullets 与 body 可二选一或同时提供，同时提供时各自占用独立区域，容量不足直接报错。 */
function addContentSlide(pptx, { title, bullets = [], body = "", fontFace = THEME.fontFace, notes = "" } = {}) {
  const titleText = prepareSlideTitle(title);
  if (!Array.isArray(bullets)) {
    throw new LayoutError("addContentSlide 的 bullets 必须是数组");
  }
  const bulletItems = bullets.map((item) => String(item));
  const bodyText = String(body ?? "").trim();
  const hasBullets = bulletItems.length > 0;
  // 同时有列表和补充正文时上下分区，避免两个文本框互相覆盖；单区时用完整内容区。
  const bulletHeight = hasBullets && bodyText ? CONTENT_HEIGHT * 0.52 : CONTENT_HEIGHT - 0.25;
  const bodyTop = hasBullets ? SLIDE.bodyTop + bulletHeight + 0.15 : SLIDE.bodyTop;
  const bodyHeight = SLIDE.bodyBottom - bodyTop;
  if (hasBullets) {
    assertTextFits(bulletItems.join("\n"), CONTENT_WIDTH, bulletHeight, {
      fontSize: THEME.bodySize,
      lineSpacing: 1.3,
      bullet: true,
      paragraphSpacing: BULLET_PARAGRAPH_SPACING_PT,
    });
  }
  if (bodyText) {
    assertTextFits(bodyText, CONTENT_WIDTH, bodyHeight, { fontSize: THEME.bodySize, lineSpacing: 1.3 });
  }
  // 所有容量检查先于 newSlide，失败时不会把半成品幻灯片留在演示文稿中。
  const slide = newSlide(pptx);
  writeSlideTitle(slide, titleText, fontFace);
  if (hasBullets) {
    slide.addText(bulletItems.map((item) => ({
      text: item,
      options: { bullet: { type: "bullet" }, breakLine: true },
    })), {
      x: SLIDE.margin, y: SLIDE.bodyTop, w: CONTENT_WIDTH, h: bulletHeight,
      fontFace, fontSize: THEME.bodySize, color: THEME.text, valign: "top", margin: 0.02,
      paraSpaceAfter: BULLET_PARAGRAPH_SPACING_PT, fit: "none",
    });
  }
  if (bodyText) {
    slide.addText(bodyText, {
      x: SLIDE.margin, y: bodyTop, w: CONTENT_WIDTH, h: bodyHeight,
      fontFace, fontSize: THEME.bodySize, color: THEME.text, valign: "top", margin: 0.02, fit: "none",
    });
  }
  addPageNumber(slide, pptx.slides.length, fontFace);
  return addNotes(slide, notes);
}

/** 读取图片尺寸并按内容区比例缩放，返回居中后的图片框坐标；MIME 以文件内容而非扩展名为准。 */
function fitImageBox(imagePath, box) {
  const data = fs.readFileSync(imagePath);
  const dimensions = readImageDimensions(data);
  if (!dimensions || !dimensions.width || !dimensions.height) {
    throw new LayoutError(`无法读取图片尺寸：${imagePath}，请使用 PNG/JPG/GIF/BMP`);
  }
  const mime = IMAGE_MIME_TYPES[String(dimensions.type).toLowerCase()];
  if (!mime) {
    throw new LayoutError(`不支持的图片格式：${dimensions.type}，请先转换为 PNG/JPG`);
  }
  const ratio = dimensions.width / dimensions.height;
  let width = box.w;
  let height = width / ratio;
  if (height > box.h) {
    height = box.h;
    width = height * ratio;
  }
  return {
    data,
    mime,
    x: box.x + (box.w - width) / 2,
    y: box.y + (box.h - height) / 2,
    w: width,
    h: height,
  };
}

/** 添加单图页：图片按比例缩放并居中，图题放在图下方，容量不足会要求拆页。 */
function addFigureSlide(pptx, { title, imagePath, caption = "", fontFace = THEME.fontFace, notes = "" } = {}) {
  if (!imagePath) {
    throw new LayoutError("addFigureSlide 需要 imagePath");
  }
  const titleText = prepareSlideTitle(title);
  const captionText = String(caption ?? "").trim();
  const captionHeight = captionText ? 0.62 : 0;
  if (captionText) {
    assertTextFits(captionText, CONTENT_WIDTH, captionHeight - 0.08, { fontSize: THEME.smallSize, lineSpacing: 1.15 });
  }
  const box = {
    x: SLIDE.margin,
    y: SLIDE.bodyTop,
    w: CONTENT_WIDTH,
    h: CONTENT_HEIGHT - captionHeight - 0.15,
  };
  const image = fitImageBox(imagePath, box);
  // 图片读取、比例和标题/图题容量全部通过后再创建幻灯片，保证失败不留半成品页。
  const slide = newSlide(pptx);
  writeSlideTitle(slide, titleText, fontFace);
  slide.addImage({
    data: `${image.mime};base64,${image.data.toString("base64")}`,
    x: image.x, y: image.y, w: image.w, h: image.h,
    altText: captionText || titleText,
  });
  if (captionText) {
    slide.addText(captionText, {
      x: SLIDE.margin, y: SLIDE.bodyBottom - 0.55, w: CONTENT_WIDTH, h: 0.55,
      fontFace, fontSize: THEME.smallSize, color: THEME.muted, align: "center", valign: "middle", margin: 0,
    });
  }
  addPageNumber(slide, pptx.slides.length, fontFace);
  return addNotes(slide, notes);
}

/** 计算表格各列宽度（英寸）并验证表格内容和字号能放进当前页内容区。 */
function allocateTableColumns(rows, totalWidth = CONTENT_WIDTH) {
  const columns = Array.isArray(rows[0]) ? rows[0].length : 0;
  if (columns === 0) {
    throw new LayoutError("表格至少需要一列");
  }
  if (rows.some((row) => !Array.isArray(row) || row.length !== columns)) {
    throw new LayoutError("表格每一行的列数必须一致");
  }
  const weights = Array.from({ length: columns }, (_, column) => {
    return Math.max(8, ...rows.map((row) => displayUnits(row[column]))) + 4;
  });
  const totalWeight = weights.reduce((sum, value) => sum + value, 0);
  const widths = weights.map((value) => (totalWidth * value) / totalWeight);
  // 最窄列至少 0.55 in，避免文字被挤成逐字换行；若列数过多则直接报错要求拆页。
  if (Math.min(...widths) < 0.55) {
    throw new LayoutError("表格列数过多，列宽不足 0.55 in；请拆分表格或减少列");
  }
  return widths;
}

/** 添加原生表格页；重复表头由表格样式保证可读，放不下时抛出 LayoutError 要求拆页。 */
function addTableSlide(pptx, { title, rows = [], fontSize = 12, fontFace = THEME.fontFace, notes = "" } = {}) {
  if (!Array.isArray(rows) || rows.length === 0 || rows.some((row) => !Array.isArray(row))) {
    throw new LayoutError("addTableSlide 需要二维 rows 数组");
  }
  if (rows.some((row) => row.some((cell) => cell !== null && typeof cell === "object"))) {
    // 估算与写表都按纯文本处理单元格，拒绝对象/数组避免渲染成 [object Object] 或网格错位。
    throw new LayoutError("addTableSlide 单元格只支持字符串或数字，富文本对象请转换为文本");
  }
  const titleText = prepareSlideTitle(title);
  const widths = allocateTableColumns(rows);
  let estimatedHeight = 0;
  for (const row of rows) {
    const rowHeight = Math.max(...row.map((cell, column) => estimateTextHeight(
      cell,
      widths[column],
      { fontSize, lineSpacing: 1.15, marginIn: 0.06 },
    ))) + 0.08;
    estimatedHeight += rowHeight;
  }
  if (estimatedHeight > CONTENT_HEIGHT - 0.15) {
    throw new LayoutError(
      `表格估算高度 ${estimatedHeight.toFixed(2)} in 超出版面 ${(CONTENT_HEIGHT - 0.15).toFixed(2)} in；请拆分表格或拆页`,
    );
  }
  // 标题、列宽、单元格类型和表格高度都在创建幻灯片前校验，失败不留半成品页。
  const slide = newSlide(pptx);
  writeSlideTitle(slide, titleText, fontFace);
  const tableRows = rows.map((row, rowIndex) => row.map((cell) => ({
    text: String(cell ?? ""),
    options: {
      bold: rowIndex === 0,
      color: rowIndex === 0 ? "FFFFFF" : THEME.text,
      fill: rowIndex === 0 ? { color: THEME.tableHeader } : (rowIndex % 2 === 0 ? { color: THEME.tableStripe } : undefined),
    },
  })));
  slide.addTable(tableRows, {
    x: SLIDE.margin,
    y: SLIDE.bodyTop,
    w: CONTENT_WIDTH,
    colW: widths,
    fontFace,
    fontSize,
    margin: 0.06,
    valign: "middle",
    border: { type: "solid", color: "C7D0DA", pt: 1 },
    autoPage: false,
  });
  addPageNumber(slide, pptx.slides.length, fontFace);
  return addNotes(slide, notes);
}

/** 把已构造演示文稿写入目标路径，创建父目录并返回绝对路径。 */
async function writePresentation(pptx, outputPath) {
  if (!pptx || !outputPath) {
    throw new LayoutError("writePresentation 需要演示文稿与输出路径");
  }
  const resolved = path.resolve(outputPath);
  fs.mkdirSync(path.dirname(resolved), { recursive: true });
  await pptx.writeFile({ fileName: resolved });
  return resolved;
}

module.exports = {
  CONTENT_HEIGHT,
  CONTENT_WIDTH,
  LayoutError,
  SLIDE,
  THEME,
  addContentSlide,
  addFigureSlide,
  addNotes,
  addPageNumber,
  addSectionSlide,
  addTableSlide,
  addTitleSlide,
  assertTextFits,
  createPresentation,
  displayUnits,
  estimateTextHeight,
  writePresentation,
};
