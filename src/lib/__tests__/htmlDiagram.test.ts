import { describe, expect, it } from "vitest";

import {
  buildDownloadableHtmlDocument,
  buildHtmlDiagramDocument,
  clampDiagramHeight,
  HTML_DIAGRAM_MSG_RESIZE,
  HTML_DIAGRAM_MSG_THEME,
  isVisualHtml,
  MAX_DIAGRAM_HEIGHT,
  MIN_DIAGRAM_HEIGHT,
  STRICT_SANDBOX_CSP,
} from "@/lib/htmlDiagram";

describe("htmlDiagram sandbox document helpers", () => {
  it("distinguishes visual HTML diagrams from plain HTML teaching snippets", () => {
    expect(isVisualHtml("<style>.box{display:grid}</style><div class='box'>A</div>")).toBe(true);
    expect(isVisualHtml("<!doctype html><html><body><div>Hi</div></body></html>")).toBe(true);
    expect(isVisualHtml("<svg viewBox='0 0 100 100'><circle r='10'/></svg>")).toBe(true);
    expect(isVisualHtml("<canvas id='c'></canvas>")).toBe(true);

    expect(isVisualHtml("<form><input type='text' /><button>提交</button></form>")).toBe(false);
    expect(isVisualHtml("<div class='card'><p>纯标签示例</p></div>")).toBe(false);
  });

  it("wraps concise HTML fragments with CSP, Mentorly theme tokens, and bridge script", () => {
    const doc = buildHtmlDiagramDocument("<style>.a{color:var(--accent)}</style><div class='a'>Hello</div>", {
      id: "diag-1",
      isDark: true,
      strictCsp: true,
      measureHeight: true,
    });

    expect(doc).toContain("<!doctype html>");
    expect(doc).toContain('data-theme="dark"');
    expect(doc).toContain(STRICT_SANDBOX_CSP);
    expect(doc).toContain("data-mentorly-base");
    expect(doc).toContain("--tone-blue-bg");
    expect(doc).toContain(HTML_DIAGRAM_MSG_RESIZE);
    expect(doc).toContain(HTML_DIAGRAM_MSG_THEME);
    expect(doc).toContain('"diag-1"');
  });

  it("injects tokens and bridge cleanly into full HTML5 documents without corrupting $& sequences", () => {
    const fullDoc = `<!doctype html>
<html lang="zh-CN">
<head><title>Demo</title></head>
<body><script>const s = "$& $' $$";</script></body>
</html>`;
    const wrapped = buildHtmlDiagramDocument(fullDoc, {
      id: "diag-full",
      isDark: false,
      strictCsp: false,
      measureHeight: false,
    });

    expect(wrapped).toContain('data-theme="light"');
    expect(wrapped).not.toContain(STRICT_SANDBOX_CSP);
    expect(wrapped).toContain("data-mentorly-base");
    expect(wrapped).toContain('const s = "$& $\' $$";');
    expect(wrapped).not.toContain(HTML_DIAGRAM_MSG_RESIZE);
    expect(wrapped).toContain(HTML_DIAGRAM_MSG_THEME);
  });

  it("builds self-contained downloadable HTML without iframe bridge script", () => {
    const standalone = buildDownloadableHtmlDocument("<style>.x{padding:8px}</style><div class='x'>OK</div>", true);
    expect(standalone).toContain('data-theme="dark"');
    expect(standalone).toContain("data-mentorly-base");
    expect(standalone).not.toContain(HTML_DIAGRAM_MSG_RESIZE);
    expect(standalone).not.toContain(HTML_DIAGRAM_MSG_THEME);
    expect(standalone).not.toContain(STRICT_SANDBOX_CSP);
  });

  it("clamps reported heights safely", () => {
    expect(clampDiagramHeight(Number.NaN)).toBeNull();
    expect(clampDiagramHeight(-20)).toBeNull();
    expect(clampDiagramHeight("300")).toBeNull();
    expect(clampDiagramHeight(40)).toBe(MIN_DIAGRAM_HEIGHT);
    expect(clampDiagramHeight(320.2)).toBe(321);
    expect(clampDiagramHeight(5000)).toBe(MAX_DIAGRAM_HEIGHT);
  });
});
