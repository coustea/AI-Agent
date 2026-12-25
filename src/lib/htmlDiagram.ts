/**
 * HTML 交互式图解沙箱文档构建、标题提取、主题切换与下载辅助函数。
 */
import { downloadBlobContent } from "@/lib/files";

export type HtmlCanvasTheme = "auto" | "light" | "dark";

/** 在跟随系统主题与独立浅/深预览画布之间切换下一状态。 */
export function nextCanvasTheme(current: HtmlCanvasTheme, docDark: boolean): HtmlCanvasTheme {
  if (current === "auto") return docDark ? "light" : "dark";
  return current === "light" ? "dark" : "light";
}

export const MIN_DIAGRAM_HEIGHT = 120;
export const MAX_DIAGRAM_HEIGHT = 860;
export const DEFAULT_DIAGRAM_HEIGHT = 240;

export const HTML_DIAGRAM_MSG_RESIZE = "mentorly-diagram-resize";
export const HTML_DIAGRAM_MSG_MEASURE = "mentorly-diagram-measure";
export const HTML_DIAGRAM_MSG_ERROR = "mentorly-diagram-error";
export const HTML_DIAGRAM_MSG_THEME = "mentorly-diagram-theme";

/** 内联图解严格零外联 CSP：禁止外部脚本、图片、字体与网络请求，仅允许内联样式/脚本及 data:/blob:。 */
export const STRICT_SANDBOX_CSP =
  "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data: blob:; font-src data:;";

const VISUAL_HTML_RE =
  /<!doctype\b|<html[\s>]|<style[\s>]|<svg[\s>]|<canvas[\s>]|\bclass\s*=\s*["'][^"']*\bg-root\b|\bdata-diagram\b/i;
const FULL_HTML_DOC_RE = /^\s*(?:<!doctype\b|<html[\s>])/i;

const TITLE_PATTERNS = [
  /<title\b[^>]*>([\s\S]*?)<\/title>/i,
  /<h1\b[^>]*>([\s\S]*?)<\/h1>/i,
  /<h2\b[^>]*>([\s\S]*?)<\/h2>/i,
  /<h3\b[^>]*>([\s\S]*?)<\/h3>/i,
  /\bclass\s*=\s*["'][^"']*\bg-title\b[^"']*["'][^>]*>([\s\S]*?)<\/[a-z0-9]+>/i,
  /\baria-label\s*=\s*["']([^"']{2,64})["']/i,
];

function decodeBasicEntities(text: string): string {
  return text
    .replace(/&amp;/gi, "&")
    .replace(/&lt;/gi, "<")
    .replace(/&gt;/gi, ">")
    .replace(/&quot;/gi, '"')
    .replace(/&#39;|&apos;/gi, "'")
    .replace(/&nbsp;/gi, " ");
}

/**
 * 从 HTML 源码中提取语义标题（依次匹配 title / h1~h3 / .g-title / aria-label）。
 * 用于在卡片顶栏与 Canvas 画布侧栏展示真实图解标题，而非千篇一律的“HTML 图解”。
 */
export function extractHtmlDiagramTitle(rawHtml: string): string | null {
  const withoutScriptsAndStyles = rawHtml
    .replace(/<script\b[^>]*>[\s\S]*?<\/script>/gi, " ")
    .replace(/<style\b[^>]*>[\s\S]*?<\/style>/gi, " ");

  for (const pattern of TITLE_PATTERNS) {
    const match = pattern.exec(withoutScriptsAndStyles);
    if (!match?.[1]) continue;
    const cleaned = decodeBasicEntities(match[1].replace(/<[^>]+>/g, " "))
      .replace(/\s+/g, " ")
      .trim();
    if (cleaned.length >= 2) {
      return cleaned.length > 48 ? `${cleaned.slice(0, 47).trimEnd()}…` : cleaned;
    }
  }
  return null;
}

const INLINE_HEADING_RE =
  /<h[1-3]\b[^>]*>|\bclass\s*=\s*["'][^"']*\bg-title\b[^"']*["']/i;

/** 判断 HTML 图解正文是否已自带可见标题（h1~h3 或 .g-title），用于避免卡片顶栏与图内主标题重复展示。 */
export function hasInlineDiagramHeading(rawHtml: string): boolean {
  const withoutScriptsAndStyles = rawHtml
    .replace(/<script\b[^>]*>[\s\S]*?<\/script>/gi, " ")
    .replace(/<style\b[^>]*>[\s\S]*?<\/style>/gi, " ");
  return INLINE_HEADING_RE.test(withoutScriptsAndStyles);
}

/**
 * 判断 `html` 代码块是否为可视化图解或完整页面。
 * 含样式、文档根、矢量/画布标签或宿主 `.g-root` 图解容器时默认进入预览态；
 * 纯 HTML 教学小片段默认进入代码态（仍可一键切换预览）。
 */
export function isVisualHtml(code: string): boolean {
  return VISUAL_HTML_RE.test(code);
}

export type DiagramBuildStage = 0 | 1 | 2;

const STREAMING_VISUAL_PREFIX_RE = /^(?:$|<!|<html|<st|<sv|<ca|<div|<sec|<main|<art)/i;
const SCRIPT_TAG_RE = /<script[\s>]/i;
const STYLE_BLOCK_RE = /<style\b[^>]*>[\s\S]*?(?:<\/style>|$)/gi;
const GRAPHIC_TAG_RE = /<svg[\s>]|<canvas[\s>]/i;

/**
 * 流式未闭合期间的宽松图解识别：
 * 除已命中 `isVisualHtml` 外，若内容尚处于开头前缀（如注释、文档根或容器起手），
 * 提前进入等待动画，避免首段 token 短暂闪现原始 HTML 源码。
 */
export function isStreamingVisualHtml(code: string): boolean {
  if (isVisualHtml(code)) return true;
  const trimmed = code.trimStart();
  return trimmed.length < 96 && STREAMING_VISUAL_PREFIX_RE.test(trimmed);
}

/** 根据已生成的 HTML 结构静默推导当前构建阶段（0=构思结构，1=绘制视觉，2=编排交互）。 */
export function getDiagramBuildStage(code: string): DiagramBuildStage {
  if (SCRIPT_TAG_RE.test(code)) return 2;
  const withoutStyle = code.replace(STYLE_BLOCK_RE, " ");
  if (GRAPHIC_TAG_RE.test(withoutStyle) || withoutStyle.trim().length > 160) return 1;
  return 0;
}

/** 钳制沙箱上报的文档高度，避免无效数值或极端高度撑爆聊天滚动流。 */
export function clampDiagramHeight(raw: unknown): number | null {
  if (typeof raw !== "number" || !Number.isFinite(raw) || raw <= 0) return null;
  return Math.min(MAX_DIAGRAM_HEIGHT, Math.max(MIN_DIAGRAM_HEIGHT, Math.ceil(raw)));
}

/**
 * Mentorly 亮/暗双主题编辑级视觉令牌、低优先级排版与控件美化层（@layer mentorly-base），
 * 以及可选的轻量生成式 UI 原子样式（@layer mentorly-ui）。
 * 均置于 CSS @layer 内，确保完整 HTML 产物的自定义样式始终无冲突优先覆盖。
 */
const MENTORLY_DIAGRAM_BASE_CSS = `
@layer mentorly-base, mentorly-ui;

:root {
  --bg: #FAF9F5;
  --background: #FAF9F5;
  --card: #FFFFFF;
  --content: #FFFFFF;
  --surface: #F5F4EE;
  --surface-hover: #ECEAE1;
  --surface-elevated: #FFFFFF;
  --fg: #141413;
  --foreground: #141413;
  --muted: #5E5D59;
  --muted-foreground: #5E5D59;
  --border: #E5E3DA;
  --card-border: #E5E3DA;
  --border-strong: #D5D2C6;
  --primary: #D97757;
  --primary-foreground: #FFFFFF;
  --secondary: #F0EEE6;
  --secondary-foreground: #141413;
  --accent: #C15F3C;
  --accent-soft: #F9EFEA;
  --accent-border: #E2A993;
  --accent-fg: #9E492B;
  --success: #2C7A4B;
  --warning: #A35B14;
  --error: #C43E32;
  --tone-blue-bg: #EFF5FD;
  --tone-blue-border: #96B7E5;
  --tone-blue-fg: #1C4A8E;
  --tone-blue-sub: #3063AD;
  --tone-green-bg: #EDF7F1;
  --tone-green-border: #82C29E;
  --tone-green-fg: #22663D;
  --tone-green-sub: #2C7A4B;
  --tone-amber-bg: #FEF6E9;
  --tone-amber-border: #DFBA72;
  --tone-amber-fg: #8A4D07;
  --tone-amber-sub: #A35B14;
  --tone-purple-bg: #F4F2FB;
  --tone-purple-border: #B4AEDF;
  --tone-purple-fg: #4B3D9E;
  --tone-purple-sub: #6354B8;
  --tone-red-bg: #FDF1F0;
  --tone-red-border: #E39B95;
  --tone-red-fg: #9E2B22;
  --tone-red-sub: #C43E32;
  --chart-1: #C15F3C;
  --chart-2: #2E64A8;
  --chart-3: #2C7A4B;
  --chart-4: #B87414;
  --chart-5: #6354B8;
  --chart-6: #1E7A84;
  --ring-subtle: rgba(20, 20, 19, 0.06);
  --shadow-xs: 0 1px 2px rgba(20, 20, 19, 0.05), 0 1px 1px rgba(20, 20, 19, 0.03);
  --shadow-sm: 0 2px 10px -3px rgba(20, 20, 19, 0.08), 0 1px 3px rgba(20, 20, 19, 0.04);
  --shadow-md: 0 12px 30px -12px rgba(20, 20, 19, 0.14), 0 2px 8px rgba(20, 20, 19, 0.05);
  --radius-sm: 8px;
  --radius-md: 12px;
  --radius-lg: 16px;
  --radius-pill: 9999px;
  --font-sans: "Inter", -apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
  --font-serif: "Newsreader", "Source Serif 4", "Songti SC", "Noto Serif SC", "Source Han Serif SC", Georgia, serif;
  --font-mono: "JetBrains Mono", ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
}

html[data-theme="dark"] {
  --bg: #262624;
  --background: #262624;
  --card: #30302E;
  --content: #30302E;
  --surface: #232220;
  --surface-hover: #3A3936;
  --surface-elevated: #363532;
  --fg: #FAF9F5;
  --foreground: #FAF9F5;
  --muted: #A6A49B;
  --muted-foreground: #A6A49B;
  --border: #3E3D39;
  --card-border: #3E3D39;
  --border-strong: #52504A;
  --primary: #D97757;
  --primary-foreground: #FFFFFF;
  --secondary: #363532;
  --secondary-foreground: #FAF9F5;
  --accent: #E58C6D;
  --accent-soft: #3A2922;
  --accent-border: #784838;
  --accent-fg: #F4B69F;
  --success: #4ADE80;
  --warning: #FBBF24;
  --error: #F87171;
  --tone-blue-bg: #1D2838;
  --tone-blue-border: #35527A;
  --tone-blue-fg: #96BEFF;
  --tone-blue-sub: #74A3F0;
  --tone-green-bg: #1B2C22;
  --tone-green-border: #2E6245;
  --tone-green-fg: #82E0B3;
  --tone-green-sub: #5FC596;
  --tone-amber-bg: #2E2415;
  --tone-amber-border: #664C21;
  --tone-amber-fg: #F5C773;
  --tone-amber-sub: #D9A952;
  --tone-purple-bg: #262336;
  --tone-purple-border: #4E487D;
  --tone-purple-fg: #C4BCFF;
  --tone-purple-sub: #A59BF0;
  --tone-red-bg: #311D1C;
  --tone-red-border: #733834;
  --tone-red-fg: #F59D99;
  --tone-red-sub: #E07D79;
  --chart-1: #E58C6D;
  --chart-2: #74A3F0;
  --chart-3: #5FC596;
  --chart-4: #F5C773;
  --chart-5: #A59BF0;
  --chart-6: #56C6D1;
  --ring-subtle: rgba(255, 255, 255, 0.08);
  --shadow-xs: 0 1px 2px rgba(0, 0, 0, 0.28), inset 0 1px 0 rgba(255, 255, 255, 0.05);
  --shadow-sm: 0 4px 16px -4px rgba(0, 0, 0, 0.4), inset 0 1px 0 rgba(255, 255, 255, 0.05);
  --shadow-md: 0 16px 36px -12px rgba(0, 0, 0, 0.56), inset 0 1px 0 rgba(255, 255, 255, 0.06);
}

@layer mentorly-base {
  *, *::before, *::after { box-sizing: border-box; }
  html {
    color-scheme: light;
    height: auto;
    font-family: var(--font-sans);
    font-size: 14px;
    color: var(--fg);
    background: var(--card);
    accent-color: var(--accent);
    -webkit-font-smoothing: antialiased;
    -moz-osx-font-smoothing: grayscale;
    scrollbar-width: thin;
    scrollbar-color: var(--border-strong) transparent;
  }
  html[data-theme="dark"] { color-scheme: dark; }
  body {
    margin: 0;
    padding: 22px 24px;
    height: fit-content;
    min-height: 0;
    line-height: 1.65;
    color: var(--fg);
    background: transparent;
    overflow-x: auto;
    container-type: inline-size;
  }
  h1, h2, h3, h4 {
    margin: 0 0 0.4em;
    color: var(--fg);
    letter-spacing: -0.018em;
    line-height: 1.3;
    text-wrap: balance;
  }
  h1 { font-family: var(--font-serif); font-size: 1.35rem; font-weight: 600; }
  h2 { font-family: var(--font-serif); font-size: 1.15rem; font-weight: 600; }
  h3 { font-size: 0.98rem; font-weight: 600; }
  p { margin: 0 0 0.7em; text-wrap: pretty; }
  p:last-child { margin-bottom: 0; }
  hr { border: 0; border-top: 1px solid var(--border); margin: 14px 0; }
  code, kbd {
    font-family: var(--font-mono);
    font-size: 0.86em;
    padding: 0.1em 0.38em;
    border-radius: 5px;
    background: var(--surface);
    border: 1px solid var(--border);
  }
  svg { max-width: 100%; height: auto; }
  img, canvas, video { max-width: 100%; }
  button, input, select, textarea { font: inherit; color: inherit; }
  button {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 6px;
    border-radius: var(--radius-sm);
    border: 0;
    background: var(--card);
    color: var(--fg);
    padding: 6px 12px;
    font-size: 12.5px;
    font-weight: 500;
    line-height: 1.25;
    cursor: pointer;
    box-shadow: var(--shadow-xs), inset 0 0 0 1px var(--ring-subtle);
    transition: background-color 150ms ease, color 150ms ease, transform 120ms ease, box-shadow 150ms ease;
  }
  button:hover:not(:disabled) { background: var(--surface-hover); box-shadow: var(--shadow-sm), inset 0 0 0 1px var(--ring-subtle); }
  button:active:not(:disabled) { transform: scale(0.98); }
  button:disabled { opacity: 0.42; cursor: not-allowed; box-shadow: inset 0 0 0 1px var(--ring-subtle); }
  button:focus-visible, input:focus-visible, select:focus-visible, textarea:focus-visible {
    outline: none;
    box-shadow: 0 0 0 2px var(--card), 0 0 0 4px var(--accent);
  }
  input[type="range"] {
    -webkit-appearance: none;
    appearance: none;
    height: 6px;
    border-radius: var(--radius-pill);
    background: var(--border);
    cursor: pointer;
  }
  input[type="range"]::-webkit-slider-thumb {
    -webkit-appearance: none;
    appearance: none;
    width: 16px;
    height: 16px;
    border-radius: 50%;
    background: var(--accent);
    border: 2px solid var(--card);
    box-shadow: 0 1px 4px rgba(0, 0, 0, 0.22);
    transition: transform 140ms ease;
  }
  input[type="range"]::-webkit-slider-thumb:hover { transform: scale(1.12); }
  input[type="range"]::-moz-range-thumb {
    width: 16px;
    height: 16px;
    border-radius: 50%;
    background: var(--accent);
    border: 2px solid var(--card);
    box-shadow: 0 1px 4px rgba(0, 0, 0, 0.22);
  }
  select, input[type="text"], input[type="number"], input[type="search"] {
    border: 1px solid var(--border-strong);
    background: var(--card);
    border-radius: var(--radius-sm);
    padding: 5px 10px;
    font-size: 12.5px;
  }
  table {
    width: 100%;
    border-collapse: separate;
    border-spacing: 0;
    font-size: 13px;
    font-variant-numeric: tabular-nums;
    border: 0;
    border-radius: var(--radius-md);
    background: var(--card);
    box-shadow: var(--shadow-sm), inset 0 0 0 1px var(--ring-subtle);
    overflow: hidden;
  }
  th, td { padding: 8px 12px; text-align: left; border-bottom: 1px solid color-mix(in oklab, var(--border) 60%, transparent); }
  th { background: var(--surface); font-size: 12px; font-weight: 600; color: var(--muted); }
  tr:last-child td { border-bottom: 0; }
  tbody tr:hover td { background: color-mix(in oklab, var(--accent-soft) 45%, transparent); }
  @media (prefers-reduced-motion: reduce) {
    *, *::before, *::after {
      animation-duration: 0.01ms !important;
      transition-duration: 0.01ms !important;
    }
  }
}

@layer mentorly-ui {
  .g-root { display: grid; gap: 12px; min-width: 0; }
  .g-header { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px 14px; }
  .g-title { font-family: var(--font-serif); font-size: 1.08rem; font-weight: 600; color: var(--fg); letter-spacing: -0.02em; margin: 0; }
  .g-pill { display: inline-flex; align-items: center; gap: 6px; padding: 3px 10px; border-radius: var(--radius-pill); font: 600 11px var(--font-mono); font-variant-numeric: tabular-nums; background: var(--accent-soft); color: var(--accent-fg); border: 0; }
  .g-stage { position: relative; border-radius: var(--radius-lg); background: var(--surface); padding: 14px; overflow: hidden; }
  .g-stage svg, .g-stage canvas { display: block; width: 100%; height: auto; }
  .g-toolbar { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px 12px; padding: 8px 12px; border-radius: var(--radius-md); background: var(--surface); border: 0; }
  .g-btn { border: 0; background: var(--card); color: var(--fg); border-radius: var(--radius-sm); padding: 5px 11px; font-size: 12px; font-weight: 500; box-shadow: var(--shadow-xs), inset 0 0 0 1px var(--ring-subtle); }
  .g-btn-primary { background: var(--accent); border: 0; color: #FFFFFF; font-weight: 500; box-shadow: 0 2px 8px -2px color-mix(in oklab, var(--accent) 45%, transparent); }
  .g-btn-primary:hover:not(:disabled) { background: color-mix(in oklab, var(--accent) 88%, #000); box-shadow: 0 3px 10px -2px color-mix(in oklab, var(--accent) 55%, transparent); }
  .g-tabs { display: inline-flex; flex-wrap: wrap; gap: 4px; padding: 3px; border-radius: 10px; background: var(--card); border: 0; box-shadow: var(--shadow-xs); }
  .g-tab { border: 0; background: transparent; box-shadow: none; padding: 4px 10px; border-radius: 7px; font-size: 11.5px; color: var(--muted); }
  .g-tab:hover:not(:disabled) { background: var(--surface-hover); color: var(--fg); box-shadow: none; }
  .g-tab[aria-selected="true"], .g-tab.active { background: var(--accent-soft); color: var(--accent-fg); box-shadow: none; }
  .g-legend { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 14px; font-size: 11.5px; color: var(--muted); }
  .g-legend-item { display: inline-flex; align-items: center; gap: 6px; }
  .g-dot { width: 8px; height: 8px; border-radius: 999px; flex-shrink: 0; }
  .g-kpi-strip { display: flex; flex-wrap: wrap; gap: 8px; }
  .g-kpi { flex: 1 1 110px; display: grid; gap: 2px; padding: 8px 12px; border-radius: var(--radius-sm); background: var(--surface); border: 0; }
  .g-kpi-label { font-size: 11px; color: var(--muted); }
  .g-kpi-value { font: 600 1.05rem var(--font-mono); font-variant-numeric: tabular-nums; color: var(--fg); }
  /* 交互式模拟器实体原语（内存页帧、队列槽位、封包、状态码与单行实时状态条） */
  .g-tone-accent { background: var(--accent-soft); color: var(--accent-fg); box-shadow: inset 0 0 0 1px color-mix(in oklab, var(--accent-border) 65%, transparent); }
  .g-tone-blue { background: var(--tone-blue-bg); color: var(--tone-blue-fg); box-shadow: inset 0 0 0 1px color-mix(in oklab, var(--tone-blue-border) 65%, transparent); }
  .g-tone-green { background: var(--tone-green-bg); color: var(--tone-green-fg); box-shadow: inset 0 0 0 1px color-mix(in oklab, var(--tone-green-border) 65%, transparent); }
  .g-tone-amber { background: var(--tone-amber-bg); color: var(--tone-amber-fg); box-shadow: inset 0 0 0 1px color-mix(in oklab, var(--tone-amber-border) 65%, transparent); }
  .g-tone-purple { background: var(--tone-purple-bg); color: var(--tone-purple-fg); box-shadow: inset 0 0 0 1px color-mix(in oklab, var(--tone-purple-border) 65%, transparent); }
  .g-tone-red { background: var(--tone-red-bg); color: var(--tone-red-fg); box-shadow: inset 0 0 0 1px color-mix(in oklab, var(--tone-red-border) 65%, transparent); }
  .g-cell { display: grid; place-items: center; gap: 2px; min-height: 52px; padding: 8px 10px; border-radius: var(--radius-md); background: var(--card); color: var(--fg); text-align: center; box-shadow: var(--shadow-xs), inset 0 0 0 1px var(--ring-subtle); transition: transform 180ms ease, background-color 180ms ease, box-shadow 180ms ease; }
  .g-cell.active { transform: translateY(-2px); box-shadow: var(--shadow-md), inset 0 0 0 1.5px var(--accent); }
  .g-badge { display: inline-flex; align-items: center; gap: 4px; padding: 2px 8px; border-radius: var(--radius-pill); font: 600 10.5px var(--font-mono); font-variant-numeric: tabular-nums; background: var(--card); color: var(--fg); box-shadow: inset 0 0 0 1px var(--ring-subtle); white-space: nowrap; }
  .g-status { padding: 7px 12px; border-radius: var(--radius-sm); background: var(--surface); color: var(--fg); font: 500 12px var(--font-mono); font-variant-numeric: tabular-nums; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  /* SVG 矢量排版与防撞字光晕（paint-order: stroke 让边标注永远清晰可读、不与连线粘连） */
  .g-svg-label { font-family: var(--font-sans); font-size: 12.5px; font-weight: 600; fill: var(--fg); }
  .g-svg-sub { font-family: var(--font-sans); font-size: 10.5px; font-weight: 500; fill: var(--muted); }
  .g-svg-code { font-family: var(--font-mono); font-size: 10.5px; font-weight: 600; fill: var(--accent-fg); }
  .g-svg-edge-label { font-family: var(--font-sans); font-size: 10.5px; font-weight: 600; fill: var(--muted); paint-order: stroke; stroke: var(--surface); stroke-width: 5px; stroke-linejoin: round; }
  @keyframes g-dash-flow { from { stroke-dashoffset: 24; } to { stroke-dashoffset: 0; } }
  @keyframes g-pulse { 0%, 100% { opacity: 1; } 50% { opacity: 0.45; } }
  .g-flow-line { stroke-dasharray: 6 6; animation: g-dash-flow 1.2s linear infinite; }
  .g-pulse { animation: g-pulse 1.8s ease-in-out infinite; }
}
`.trim();

function buildBridgeScript(id: string, measureHeight: boolean): string {
  const safeId = JSON.stringify(id);
  const resizeMsg = JSON.stringify(HTML_DIAGRAM_MSG_RESIZE);
  const measureMsg = JSON.stringify(HTML_DIAGRAM_MSG_MEASURE);
  const errorMsg = JSON.stringify(HTML_DIAGRAM_MSG_ERROR);
  const themeMsg = JSON.stringify(HTML_DIAGRAM_MSG_THEME);

  return `<script>
(function(){
  var ID = ${safeId};
  function post(payload){ try { window.parent.postMessage(payload, "*"); } catch(e){} }
  function applyTheme(t){
    var dark = t === "dark";
    var next = dark ? "dark" : "light";
    var changed = document.documentElement.dataset.theme !== next;
    document.documentElement.dataset.theme = next;
    document.documentElement.classList.toggle("dark", dark);
    document.documentElement.classList.toggle("light", !dark);
    document.documentElement.style.colorScheme = next;
    if (changed) {
      try {
        window.dispatchEvent(new CustomEvent("themechange", { detail: { theme: next, dark: dark } }));
      } catch(e){}
    }
  }
  window.addEventListener("message", function(ev){
    var d = ev && ev.data;
    if (!d || d.type !== ${themeMsg}) return;
    applyTheme(d.theme);
  });
  window.addEventListener("error", function(ev){
    var msg = (ev && ev.message) || "脚本执行异常";
    post({ type: ${errorMsg}, id: ID, message: String(msg) });
  });
  window.addEventListener("unhandledrejection", function(ev){
    var r = ev && ev.reason;
    var msg = (r && r.message) ? r.message : String(r || "异步脚本异常");
    post({ type: ${errorMsg}, id: ID, message: String(msg) });
  });
  ${
    measureHeight
      ? `var lastH = 0, raf = 0;
  function measureNow(force){
    var b = document.body;
    if (!b) return;
    var rectH = b.getBoundingClientRect ? b.getBoundingClientRect().height : 0;
    var contentH = Math.max(rectH, b.offsetHeight);
    var overflowH = b.scrollHeight > contentH + 2 ? b.scrollHeight : contentH;
    var h = Math.ceil(overflowH) + 12;
    if (h > 12 && (force === true || h !== lastH)) {
      lastH = h;
      post({ type: ${resizeMsg}, id: ID, height: h });
    }
  }
  function schedule(){ if (!raf) raf = requestAnimationFrame(function(){ raf = 0; measureNow(); }); }
  // 父级主动请求尺寸时必须强制回报，避免首条 resize 早于父级监听到达后因高度未变而不再重发。
  window.addEventListener("message", function(ev){
    var d = ev && ev.data;
    if (!d || d.type !== ${measureMsg}) return;
    if (d.id && d.id !== ID) return;
    measureNow(true);
  });
  if (typeof ResizeObserver !== "undefined" && document.body) {
    new ResizeObserver(schedule).observe(document.body);
  }
  if (typeof MutationObserver !== "undefined" && document.body) {
    new MutationObserver(schedule).observe(document.body, { childList: true, subtree: true, attributes: true });
  }
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", measureNow, { once: true });
  } else {
    measureNow();
  }
  window.addEventListener("load", measureNow);
  window.addEventListener("resize", schedule);
  if (document.fonts && document.fonts.ready) { document.fonts.ready.then(schedule); }
  schedule();`
      : ""
  }
})();
</script>`;
}

function injectIntoDocument(
  rawHtml: string,
  opts: { headPrefix: string; bodySuffix: string; theme: "light" | "dark" },
): string {
  let doc = rawHtml;
  const themeClass = opts.theme === "dark" ? "dark" : "light";

  if (/<html\b/i.test(doc)) {
    doc = doc.replace(/<html\b([^>]*)>/i, (match, attrs: string) => {
      if (/\bdata-theme\s*=/i.test(attrs)) return match;
      if (/\bclass\s*=\s*["']/i.test(attrs)) {
        const withTheme = attrs.replace(/\bclass\s*=\s*(["'])/i, `class=$1${themeClass} `);
        return `<html${withTheme} data-theme="${opts.theme}">`;
      }
      return `<html${attrs} class="${themeClass}" data-theme="${opts.theme}">`;
    });
  }

  if (/<head\b[^>]*>/i.test(doc)) {
    doc = doc.replace(/<head\b[^>]*>/i, (match) => `${match}\n${opts.headPrefix}`);
  } else if (/<html\b[^>]*>/i.test(doc)) {
    doc = doc.replace(/<html\b[^>]*>/i, (match) => `${match}\n<head>\n${opts.headPrefix}\n</head>`);
  } else {
    doc = `${opts.headPrefix}\n${doc}`;
  }

  if (opts.bodySuffix) {
    if (/<\/body>/i.test(doc)) {
      doc = doc.replace(/<\/body>/i, () => `${opts.bodySuffix}\n</body>`);
    } else {
      doc = `${doc}\n${opts.bodySuffix}`;
    }
  }

  return doc;
}

interface BuildHtmlDiagramOptions {
  id: string;
  isDark: boolean;
  strictCsp?: boolean;
  measureHeight?: boolean;
}

function wrapHtmlDocument(
  rawHtml: string,
  opts: { headPrefix: string; bodySuffix: string; theme: "light" | "dark"; title?: string },
): string {
  if (FULL_HTML_DOC_RE.test(rawHtml)) {
    return injectIntoDocument(rawHtml, opts);
  }
  const titleTag = opts.title ? `<title>${opts.title}</title>\n` : "";
  const suffix = opts.bodySuffix ? `\n${opts.bodySuffix}` : "";
  const classAttr = ` class="${opts.theme === "dark" ? "dark" : "light"}"`;
  return `<!doctype html>
<html lang="zh-CN"${classAttr} data-theme="${opts.theme}">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
${titleTag}${opts.headPrefix}
</head>
<body>
${rawHtml}${suffix}
</body>
</html>`;
}

/** 构建用于沙箱 iframe srcDoc 的安全 HTML 文档（兼容精简片段与完整 HTML5 文档）。 */
export function buildHtmlDiagramDocument(
  rawHtml: string,
  { id, isDark, strictCsp = true, measureHeight = true }: BuildHtmlDiagramOptions,
): string {
  const theme = isDark ? "dark" : "light";
  const cspMeta = strictCsp
    ? `<meta http-equiv="Content-Security-Policy" content="${STRICT_SANDBOX_CSP}" />`
    : "";
  const baseStyle = `<style data-mentorly-base>${MENTORLY_DIAGRAM_BASE_CSS}</style>`;
  const headPrefix = [cspMeta, baseStyle].filter(Boolean).join("\n");
  return wrapHtmlDocument(rawHtml, {
    headPrefix,
    bodySuffix: buildBridgeScript(id, measureHeight),
    theme,
  });
}

/** 构建供用户下载并本地独立打开的自包含 `.html` 文件（不含 iframe 桥接脚本）。 */
export function buildDownloadableHtmlDocument(rawHtml: string, isDark: boolean): string {
  const standaloneCss = `${MENTORLY_DIAGRAM_BASE_CSS}\n@layer mentorly-base { html, body { background: var(--bg); } body { max-width: 960px; margin: 0 auto; padding: 32px 24px; } }`;
  const title = extractHtmlDiagramTitle(rawHtml) ?? "Mentorly 图解";
  return wrapHtmlDocument(rawHtml, {
    headPrefix: `<style data-mentorly-base>${standaloneCss}</style>`,
    bodySuffix: "",
    theme: isDark ? "dark" : "light",
    title,
  });
}

/** 将自包含 HTML 文档以 Blob 方式在新标签页中打开（供完整页面独立查看）。 */
export function openHtmlInNewTab(rawHtml: string, isDark: boolean): void {
  if (typeof window === "undefined" || typeof URL === "undefined" || typeof URL.createObjectURL !== "function") {
    return;
  }
  const html = buildDownloadableHtmlDocument(rawHtml, isDark);
  const url = URL.createObjectURL(new Blob([html], { type: "text/html;charset=utf-8" }));
  window.open(url, "_blank", "noopener,noreferrer");
  window.setTimeout(() => URL.revokeObjectURL(url), 60_000);
}

/** 打包并下载脱离 iframe 桥接脚本的自包含 .html 文件。 */
export function downloadHtmlDiagram(rawHtml: string, title: string | null, isDark: boolean): void {
  if (typeof URL === "undefined" || typeof URL.createObjectURL !== "function") return;
  const safeName = (title ?? "diagram").replace(/[\\/:*?"<>|]+/g, "-").trim() || "diagram";
  downloadBlobContent(
    buildDownloadableHtmlDocument(rawHtml, isDark),
    `${safeName}.html`,
    "text/html;charset=utf-8",
  );
}
