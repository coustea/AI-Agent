/**
 * HTML 交互式图解沙箱文档构建与安全辅助函数（纯函数，无 DOM 副作用）。
 */

export const MIN_DIAGRAM_HEIGHT = 120;
export const MAX_DIAGRAM_HEIGHT = 860;
export const DEFAULT_DIAGRAM_HEIGHT = 280;

export const HTML_DIAGRAM_MSG_RESIZE = "mentorly-diagram-resize";
export const HTML_DIAGRAM_MSG_ERROR = "mentorly-diagram-error";
export const HTML_DIAGRAM_MSG_THEME = "mentorly-diagram-theme";

/** 内联图解严格零外联 CSP：禁止外部脚本、图片、字体与网络请求，仅允许内联样式/脚本及 data:/blob:。 */
export const STRICT_SANDBOX_CSP =
  "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data: blob:; font-src data:;";

const VISUAL_HTML_RE = /<!doctype\b|<html[\s>]|<style[\s>]|<svg[\s>]|<canvas[\s>]/i;
const FULL_HTML_DOC_RE = /^\s*(?:<!doctype\b|<html[\s>])/i;

/**
 * 判断 `html` 代码块是否为可视化图解或完整页面。
 * 含样式/文档根/矢量/画布标签时默认进入预览态；纯 HTML 教学小片段默认进入代码态（仍可一键切换预览）。
 */
export function isVisualHtml(code: string): boolean {
  return VISUAL_HTML_RE.test(code);
}

/** 钳制沙箱上报的文档高度，避免无效数值或极端高度撑爆聊天滚动流。 */
export function clampDiagramHeight(raw: unknown): number | null {
  if (typeof raw !== "number" || !Number.isFinite(raw) || raw <= 0) return null;
  return Math.min(MAX_DIAGRAM_HEIGHT, Math.max(MIN_DIAGRAM_HEIGHT, Math.ceil(raw)));
}

/**
 * Mentorly 亮/暗双主题语义令牌与低优先级基础排版样式。
 * 放在 @layer mentorly-base 中，确保完整 HTML 产物自定义的样式始终优先覆盖。
 */
const MENTORLY_DIAGRAM_BASE_CSS = `
:root {
  --bg: #FAF9F6;
  --card: #FFFFFF;
  --surface: #F3F2EE;
  --fg: #1A1917;
  --muted: #66635C;
  --border: #E5E3DC;
  --border-strong: #D4D1C8;
  --accent: #B54B2A;
  --accent-soft: #FBF0EC;
  --accent-border: #D4846A;
  --accent-fg: #9F3D1E;
  --tone-blue-bg: #F1F6FA;
  --tone-blue-border: #8FB0CE;
  --tone-blue-fg: #244F7A;
  --tone-blue-sub: #3B6E9C;
  --tone-green-bg: #EEF7F2;
  --tone-green-border: #74B496;
  --tone-green-fg: #1E523A;
  --tone-green-sub: #2D6A4F;
  --tone-amber-bg: #FBF6EA;
  --tone-amber-border: #D9B468;
  --tone-amber-fg: #7A4807;
  --tone-amber-sub: #8A5309;
  --tone-purple-bg: #F4F1FA;
  --tone-purple-border: #A799CC;
  --tone-purple-fg: #46386F;
  --tone-purple-sub: #5B4B8A;
  --tone-red-bg: #FCF2F1;
  --tone-red-border: #DE938C;
  --tone-red-fg: #8C1E15;
  --tone-red-sub: #9F251B;
  --font-sans: "Inter", -apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
  --font-mono: "JetBrains Mono", ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
}

html[data-theme="dark"] {
  --bg: #1A1A18;
  --card: #222220;
  --surface: #282825;
  --fg: #ECECE8;
  --muted: #9D9B93;
  --border: #33322D;
  --border-strong: #46453E;
  --accent: #E07D5C;
  --accent-soft: #30201A;
  --accent-border: #8E4B35;
  --accent-fg: #F2A88D;
  --tone-blue-bg: #1A242E;
  --tone-blue-border: #3A5A78;
  --tone-blue-fg: #9CC5E8;
  --tone-blue-sub: #7AA9D4;
  --tone-green-bg: #182720;
  --tone-green-border: #346850;
  --tone-green-fg: #8ED4B0;
  --tone-green-sub: #6EB994;
  --tone-amber-bg: #292215;
  --tone-amber-border: #6B5324;
  --tone-amber-fg: #E9C174;
  --tone-amber-sub: #CFA454;
  --tone-purple-bg: #221E2D;
  --tone-purple-border: #584B7A;
  --tone-purple-fg: #C5B9EA;
  --tone-purple-sub: #A596D4;
  --tone-red-bg: #2B1A19;
  --tone-red-border: #783A35;
  --tone-red-fg: #F2A099;
  --tone-red-sub: #DC7E76;
}

@layer mentorly-base {
  *, *::before, *::after { box-sizing: border-box; }
  html {
    color-scheme: light;
    height: auto;
    font-family: var(--font-sans);
    color: var(--fg);
    background: transparent;
    -webkit-font-smoothing: antialiased;
  }
  html[data-theme="dark"] { color-scheme: dark; }
  body {
    margin: 0;
    padding: 16px;
    height: auto;
    line-height: 1.6;
    color: var(--fg);
    background: transparent;
    overflow-x: auto;
  }
  svg { max-width: 100%; height: auto; }
  button, input, select { font: inherit; }
  @media (prefers-reduced-motion: reduce) {
    *, *::before, *::after {
      animation-duration: 0.01ms !important;
      transition-duration: 0.01ms !important;
    }
  }
}
`.trim();

function buildBridgeScript(id: string, measureHeight: boolean): string {
  const safeId = JSON.stringify(id);
  const resizeMsg = JSON.stringify(HTML_DIAGRAM_MSG_RESIZE);
  const errorMsg = JSON.stringify(HTML_DIAGRAM_MSG_ERROR);
  const themeMsg = JSON.stringify(HTML_DIAGRAM_MSG_THEME);

  return `<script>
(function(){
  var ID = ${safeId};
  function post(payload){ try { window.parent.postMessage(payload, "*"); } catch(e){} }
  window.addEventListener("message", function(ev){
    var d = ev && ev.data;
    if (!d || d.type !== ${themeMsg}) return;
    var t = d.theme === "dark" ? "dark" : "light";
    document.documentElement.dataset.theme = t;
    document.documentElement.style.colorScheme = t;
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
  function measure(){
    raf = 0;
    var b = document.body;
    if (!b) return;
    var h = Math.ceil(Math.max(b.scrollHeight, b.offsetHeight));
    if (h > 0 && h !== lastH) {
      lastH = h;
      post({ type: ${resizeMsg}, id: ID, height: h });
    }
  }
  function schedule(){ if (!raf) raf = requestAnimationFrame(measure); }
  if (typeof ResizeObserver !== "undefined" && document.body) {
    new ResizeObserver(schedule).observe(document.body);
  }
  window.addEventListener("load", schedule);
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

  // 在 <html> 根元素补充初始主题属性，确保首帧无闪白/闪黑。
  if (/<html\b/i.test(doc)) {
    doc = doc.replace(/<html\b([^>]*)>/i, (match, attrs: string) =>
      /\bdata-theme\s*=/i.test(attrs) ? match : `<html${attrs} data-theme="${opts.theme}">`,
    );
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
  return `<!doctype html>
<html lang="zh-CN" data-theme="${opts.theme}">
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
  const standaloneCss = `${MENTORLY_DIAGRAM_BASE_CSS}\n@layer mentorly-base { html, body { background: var(--bg); } }`;
  return wrapHtmlDocument(rawHtml, {
    headPrefix: `<style data-mentorly-base>${standaloneCss}</style>`,
    bodySuffix: "",
    theme: isDark ? "dark" : "light",
    title: "Mentorly 图解",
  });
}
