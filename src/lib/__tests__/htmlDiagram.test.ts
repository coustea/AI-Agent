import { describe, expect, it } from "vitest";

import {
  buildDownloadableHtmlDocument,
  buildHtmlDiagramDocument,
  clampDiagramHeight,
  extractHtmlDiagramTitle,
  getDiagramBuildStage,
  hasInlineDiagramHeading,
  HTML_DIAGRAM_MSG_RESIZE,
  HTML_DIAGRAM_MSG_MEASURE,
  HTML_DIAGRAM_MSG_THEME,
  isStreamingVisualHtml,
  isVisualHtml,
  MAX_DIAGRAM_HEIGHT,
  MIN_DIAGRAM_HEIGHT,
  STRICT_SANDBOX_CSP,
} from "@/lib/htmlDiagram";

describe("htmlDiagram sandbox document helpers", () => {
  it("distinguishes visual HTML diagrams from plain HTML teaching snippets", () => {
    expect(isVisualHtml("<style>.box{display:grid}</style><div class='box'>A</div>")).toBe(true);
    expect(isVisualHtml("<div class='g-root'><h2 class='g-title'>分支流</h2></div>")).toBe(true);
    expect(isVisualHtml("<section data-diagram><p>状态机</p></section>")).toBe(true);
    expect(isVisualHtml("<!doctype html><html><body><div>Hi</div></body></html>")).toBe(true);
    expect(isVisualHtml("<svg viewBox='0 0 100 100'><circle r='10'/></svg>")).toBe(true);
    expect(isVisualHtml("<canvas id='c'></canvas>")).toBe(true);

    expect(isVisualHtml("<form><input type='text' /><button>提交</button></form>")).toBe(false);
    expect(isVisualHtml("<div class='card'><p>纯标签示例</p></div>")).toBe(false);
  });

  it("detects streaming visual HTML prefixes early and derives monotonic build stages", () => {
    expect(isStreamingVisualHtml("")).toBe(true);
    expect(isStreamingVisualHtml("<!-- Raft 领导者选举 -->\n<div class=\"g-")).toBe(true);
    expect(isStreamingVisualHtml("<style>.box{display:grid}</style>")).toBe(true);
    expect(isStreamingVisualHtml("<svg viewBox='0 0 100 100'>")).toBe(true);
    expect(isStreamingVisualHtml("<form><input type='text' /><button>提交</button></form>")).toBe(false);

    expect(getDiagramBuildStage("<style>.box{display:grid}</style>")).toBe(0);
    expect(getDiagramBuildStage("<style>.box{display:grid}</style><div class='g-root'><svg viewBox='0 0 10 10'></svg></div>")).toBe(1);
    expect(getDiagramBuildStage(`<style>.a{}</style><div>${"x".repeat(170)}</div>`)).toBe(1);
    expect(getDiagramBuildStage("<style>.a{}</style><div><svg></svg></div><script>const x = 1;</script>")).toBe(2);
  });

  it("extracts semantic titles from title, headings, .g-title, or aria-label while ignoring scripts", () => {
    expect(
      extractHtmlDiagramTitle("<style>.a{}</style><div><h2>TCP 三次握手状态流转演示</h2></div>"),
    ).toBe("TCP 三次握手状态流转演示");
    expect(
      extractHtmlDiagramTitle("<!doctype html><html><head><title>梯度下降 &amp; 收敛</title></head></html>"),
    ).toBe("梯度下降 & 收敛");
    expect(
      extractHtmlDiagramTitle('<script>const h = "<h1>Ignore</h1>";</script><div class="g-title">实时缓存架构</div>'),
    ).toBe("实时缓存架构");
    expect(extractHtmlDiagramTitle("<style>.a{}</style><div><span>无标题片段</span></div>")).toBeNull();
    expect(hasInlineDiagramHeading('<div class="g-root"><h2 class="g-title">主标题</h2></div>')).toBe(true);
    expect(hasInlineDiagramHeading("<!doctype html><html><head><title>仅头部标题</title></head><body><div>A</div></body></html>")).toBe(false);
  });

  it("wraps concise HTML fragments with CSP, Mentorly editorial tokens, UI layer, and themechange bridge", () => {
    const doc = buildHtmlDiagramDocument("<style>.a{color:var(--accent)}</style><div class='a'>Hello</div>", {
      id: "diag-1",
      isDark: true,
      strictCsp: true,
      measureHeight: true,
    });

    expect(doc).toContain("<!doctype html>");
    expect(doc).toContain('class="dark"');
    expect(doc).toContain('data-theme="dark"');
    expect(doc).toContain(STRICT_SANDBOX_CSP);
    expect(doc).toContain("data-mentorly-base");
    expect(doc).toContain("--tone-blue-bg");
    expect(doc).toContain("--chart-1");
    expect(doc).toContain("--font-serif");
    expect(doc).toContain("@layer mentorly-ui");
    expect(doc).toContain(".g-stage");
    expect(doc).toContain(".g-toolbar");
    expect(doc).toContain(".g-legend");
    expect(doc).toContain(".g-kpi-strip");
    expect(doc).toContain(".g-cell");
    expect(doc).toContain(".g-badge");
    expect(doc).toContain(".g-status");
    expect(doc).toContain(".g-tone-blue");
    expect(doc).toContain(".g-svg-label");
    expect(doc).toContain(".g-svg-edge-label");
    expect(doc).toContain(".g-flow-line");
    expect(doc).not.toContain(".g-seq-list");
    expect(doc).not.toContain(".g-trans-list");
    expect(doc).not.toContain(".g-node-desc");
    expect(doc).not.toContain(".g-note");
    expect(doc).toContain('new CustomEvent("themechange"');
    expect(doc).toContain(HTML_DIAGRAM_MSG_RESIZE);
    expect(doc).toContain(HTML_DIAGRAM_MSG_MEASURE);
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

  it("builds self-contained downloadable HTML with extracted title and without iframe bridge script", () => {
    const standalone = buildDownloadableHtmlDocument(
      "<style>.x{padding:8px}</style><h2>交互式图解</h2><div class='x'>OK</div>",
      true,
    );
    expect(standalone).toContain('data-theme="dark"');
    expect(standalone).toContain("<title>交互式图解</title>");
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
