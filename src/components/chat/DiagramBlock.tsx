import { lazy, Suspense, useEffect, useId, useMemo, useState } from "react";
import { Download, RotateCcw, X } from "lucide-react";
import type { CustomRendererProps } from "streamdown";

import type { DiagramLightboxProps } from "@/components/chat/DiagramLightbox";
import { HtmlSandboxFrame } from "@/components/chat/HtmlSandboxFrame";
import {
  HighlightedCodeView,
  VisualBlockFrame,
  type VisualBlockMode,
} from "@/components/chat/VisualBlockFrame";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogClose,
  DialogContent,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Skeleton } from "@/components/ui/skeleton";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { useDocumentDarkMode } from "@/hooks/useTheme";
import { downloadBlobContent, triggerFileDownload } from "@/lib/files";
import { buildDownloadableHtmlDocument, isVisualHtml } from "@/lib/htmlDiagram";

const LazyDiagramLightbox = lazy(() => import("@/components/chat/DiagramLightbox"));

type MermaidPlugin = ReturnType<typeof import("@streamdown/mermaid").createMermaidPlugin>;
let mermaidPluginPromise: Promise<MermaidPlugin> | null = null;

/** 仅在消息真正出现 Mermaid 图块时才动态加载 Mermaid 渲染引擎，显著缩减首屏包体积。 */
function loadMermaidPlugin(): Promise<MermaidPlugin> {
  if (!mermaidPluginPromise) {
    mermaidPluginPromise = import("@streamdown/mermaid").then((mod) => mod.createMermaidPlugin());
  }
  return mermaidPluginPromise;
}

export function DiagramLightbox(props: DiagramLightboxProps) {
  if (!props.open) return null;
  return (
    <Suspense fallback={null}>
      <LazyDiagramLightbox {...props} />
    </Suspense>
  );
}

function buildMermaidConfig(isDark: boolean) {
  return {
    theme: "base" as const,
    fontFamily: "var(--font-sans)",
    themeVariables: isDark
      ? {
          darkMode: true,
          background: "#222220",
          primaryColor: "#2B2B28",
          primaryTextColor: "#ECECE8",
          primaryBorderColor: "#E07D5C",
          secondaryColor: "#30201A",
          secondaryTextColor: "#ECECE8",
          secondaryBorderColor: "#B86043",
          tertiaryColor: "#262624",
          tertiaryTextColor: "#ECECE8",
          tertiaryBorderColor: "#42413C",
          lineColor: "#9D9B93",
          textColor: "#ECECE8",
          nodeBorder: "#E07D5C",
          clusterBkg: "#1A1A18",
          clusterBorder: "#3A3934",
          edgeLabelBackground: "#222220",
        }
      : {
          darkMode: false,
          background: "#FFFFFF",
          primaryColor: "#F6F5F1",
          primaryTextColor: "#1A1917",
          primaryBorderColor: "#B54B2A",
          secondaryColor: "#FBF0EC",
          secondaryTextColor: "#1A1917",
          secondaryBorderColor: "#D4846A",
          tertiaryColor: "#FAF9F6",
          tertiaryTextColor: "#1A1917",
          tertiaryBorderColor: "#D4D1C8",
          lineColor: "#66635C",
          textColor: "#1A1917",
          nodeBorder: "#B54B2A",
          clusterBkg: "#F3F2EE",
          clusterBorder: "#D4D1C8",
          edgeLabelBackground: "#FFFFFF",
        },
  };
}

function parseSvgDimensions(svg: string): { width: number; height: number } | null {
  const openTag = /<svg\b[^>]*>/i.exec(svg)?.[0];
  if (!openTag) return null;
  const vb = /\bviewBox\s*=\s*['"]\s*[\d.+\-]+\s+[\d.+\-]+\s+([\d.]+)\s+([\d.]+)\s*['"]/i.exec(openTag);
  if (vb) {
    const width = Number.parseFloat(vb[1]!);
    const height = Number.parseFloat(vb[2]!);
    if (width > 0 && height > 0) return { width, height };
  }
  const wAttr = /\bwidth\s*=\s*['"]\s*([\d.]+)(?:px)?\s*['"]/i.exec(openTag);
  const hAttr = /\bheight\s*=\s*['"]\s*([\d.]+)(?:px)?\s*['"]/i.exec(openTag);
  if (wAttr && hAttr) {
    const width = Number.parseFloat(wAttr[1]!);
    const height = Number.parseFloat(hAttr[1]!);
    if (width > 0 && height > 0) return { width, height };
  }
  return null;
}

function serializeSvgMarkup(rawSvg: string): string {
  if (typeof DOMParser === "undefined" || typeof XMLSerializer === "undefined") {
    return rawSvg;
  }
  const el = new DOMParser().parseFromString(rawSvg, "text/html").querySelector("svg");
  return el ? new XMLSerializer().serializeToString(el) : rawSvg;
}

/**
 * 标准 ` ```html ` 代码块渲染器：
 * - 含样式/完整文档/矢量/画布标签的 HTML 默认进入「预览」态，安全沙箱内联渲染；
 * - 纯标签教学小片段默认进入「代码」态（Shiki 语法高亮），右上角仍支持一键切换「预览」。
 */
export function HtmlDiagramBlock({ code, isIncomplete }: CustomRendererProps) {
  const isDark = useDocumentDarkMode();
  const visual = useMemo(() => isVisualHtml(code), [code]);
  const [userMode, setUserMode] = useState<VisualBlockMode | null>(null);
  const [fullscreenOpen, setFullscreenOpen] = useState(false);
  const [fullscreenMode, setFullscreenMode] = useState<VisualBlockMode>("preview");

  const mode: VisualBlockMode = userMode ?? (visual ? "preview" : "code");
  const trimmed = code.trim();
  const canRenderPreview = !isIncomplete && trimmed.length > 0;

  const handleDownloadHtml = () => {
    if (typeof URL === "undefined" || typeof URL.createObjectURL !== "function") return;
    downloadBlobContent(buildDownloadableHtmlDocument(code, isDark), "diagram.html", "text/html;charset=utf-8");
  };

  return (
    <>
      <VisualBlockFrame
        label={visual ? "HTML 图解" : "HTML"}
        ariaLabel="HTML 图解"
        code={code}
        highlightLanguage="html"
        mode={mode}
        onModeChange={setUserMode}
        isIncomplete={isIncomplete}
        statusText={isIncomplete && visual ? "正在构建交互式图解…" : undefined}
        copyLabel="复制 HTML 源码"
        onDownload={handleDownloadHtml}
        downloadLabel="下载 HTML 文件"
        downloadTitle="下载 .html"
        downloadDisabled={!canRenderPreview}
        onFullscreen={() => {
          setFullscreenMode("preview");
          setFullscreenOpen(true);
        }}
        fullscreenDisabled={!canRenderPreview}
      >
        {isIncomplete ? (
          <div className="p-4">
            <Skeleton className="h-48 w-full rounded-lg" />
          </div>
        ) : (
          <HtmlSandboxFrame
            code={code}
            title="HTML 图解预览"
            strictCsp
            autoHeight
            onSwitchToCode={() => setUserMode("code")}
          />
        )}
      </VisualBlockFrame>

      {fullscreenOpen && canRenderPreview && (
        <Dialog open={fullscreenOpen} onOpenChange={setFullscreenOpen}>
          <DialogContent
            showCloseButton={false}
            className="flex h-[88dvh] w-full max-w-[min(94vw,1180px)] flex-col gap-0 overflow-hidden p-0"
          >
            <DialogHeader className="flex shrink-0 flex-row items-center justify-between gap-3 border-b border-border/70 px-4 py-3">
              <DialogTitle className="truncate text-sm font-semibold">HTML 交互图解</DialogTitle>
              <div className="flex shrink-0 items-center gap-1.5">
                <Tabs
                  value={fullscreenMode}
                  onValueChange={(v) => setFullscreenMode(v as VisualBlockMode)}
                >
                  <TabsList className="h-8">
                    <TabsTrigger value="preview" className="h-6 px-2.5 text-xs">
                      预览
                    </TabsTrigger>
                    <TabsTrigger value="code" className="h-6 px-2.5 text-xs">
                      代码
                    </TabsTrigger>
                  </TabsList>
                </Tabs>
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  onClick={handleDownloadHtml}
                  className="h-8 gap-1.5 text-xs"
                >
                  <Download className="size-3.5" aria-hidden="true" />
                  <span className="hidden sm:inline">下载 .html</span>
                </Button>
                <DialogClose
                  aria-label="关闭全屏预览"
                  className="flex size-8 items-center justify-center rounded-lg border border-transparent text-muted-foreground transition-colors hover:border-border hover:bg-muted hover:text-foreground"
                >
                  <X className="size-4" aria-hidden="true" />
                </DialogClose>
              </div>
            </DialogHeader>

            <div className="min-h-0 flex-1 overflow-hidden bg-background">
              {fullscreenMode === "code" ? (
                <HighlightedCodeView
                  code={code}
                  language="html"
                  className="h-full max-h-none p-5"
                />
              ) : (
                <HtmlSandboxFrame
                  code={code}
                  title="HTML 交互图解全屏预览"
                  strictCsp
                  autoHeight={false}
                  onSwitchToCode={() => setFullscreenMode("code")}
                />
              )}
            </div>
          </DialogContent>
        </Dialog>
      )}
    </>
  );
}

export function SvgDiagramBlock({ code, isIncomplete }: CustomRendererProps) {
  const [userMode, setUserMode] = useState<VisualBlockMode | null>(null);
  const [lightboxOpen, setLightboxOpen] = useState(false);
  const [blobUrl, setBlobUrl] = useState<string | null>(null);

  const trimmed = code.trim();
  const validSvg = !isIncomplete && /<svg[\s>]/i.test(trimmed) && /<\/svg>/i.test(trimmed);
  const dims = useMemo(() => parseSvgDimensions(code), [code]);
  const aspectStyle = dims ? { aspectRatio: `${dims.width} / ${dims.height}` } : undefined;
  const mode: VisualBlockMode = !isIncomplete && !validSvg ? "code" : (userMode ?? "preview");

  useEffect(() => {
    if (!validSvg || typeof URL === "undefined" || typeof URL.createObjectURL !== "function") {
      setBlobUrl(null);
      return;
    }
    const url = URL.createObjectURL(new Blob([code], { type: "image/svg+xml;charset=utf-8" }));
    setBlobUrl(url);
    return () => URL.revokeObjectURL(url);
  }, [code, validSvg]);

  return (
    <>
      <VisualBlockFrame
        label="SVG"
        ariaLabel="SVG 图解"
        code={code}
        highlightLanguage="xml"
        mode={mode}
        onModeChange={setUserMode}
        isIncomplete={isIncomplete}
        statusText={
          isIncomplete
            ? "正在绘制矢量图解…"
            : !validSvg
              ? "未检测到完整图形节点"
              : undefined
        }
        previewDisabled={!isIncomplete && !validSvg}
        copyLabel="复制 SVG 源码"
        onDownload={() => blobUrl && triggerFileDownload(blobUrl, "diagram.svg")}
        downloadLabel="下载 SVG 文件"
        downloadTitle="下载 .svg"
        downloadDisabled={!blobUrl}
        onFullscreen={() => setLightboxOpen(true)}
        fullscreenDisabled={!blobUrl}
        bodyClassName="bg-transparent p-4 dark:bg-[#FAF8F4]/95"
      >
        {!isIncomplete && blobUrl ? (
          <button
            type="button"
            onClick={() => setLightboxOpen(true)}
            aria-label="点击放大查看 SVG 图解"
            className="mx-auto block w-full cursor-zoom-in rounded-lg text-center focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2"
          >
            <img
              src={blobUrl}
              alt="矢量图解"
              width={dims?.width}
              height={dims?.height}
              style={aspectStyle}
              className="mx-auto max-h-[min(65vh,34rem)] w-auto max-w-full object-contain"
            />
          </button>
        ) : (
          <Skeleton style={aspectStyle} className="max-h-[min(65vh,34rem)] min-h-40 w-full rounded-lg" />
        )}
      </VisualBlockFrame>

      {lightboxOpen && blobUrl && (
        <DiagramLightbox
          open={lightboxOpen}
          onClose={() => setLightboxOpen(false)}
          src={blobUrl}
          alt="矢量图解"
          download={{ url: blobUrl, filename: "diagram.svg" }}
          imageClassName="diagram-light-surface rounded-lg p-4"
        />
      )}
    </>
  );
}

export function MermaidDiagramBlock({
  code,
  isIncomplete,
  embedded = false,
}: CustomRendererProps & { embedded?: boolean }) {
  const isDark = useDocumentDarkMode();
  const rawId = useId();
  const safeUid = rawId.replace(/[^a-zA-Z0-9_-]/g, "");

  const [svgMarkup, setSvgMarkup] = useState("");
  const [renderError, setRenderError] = useState<string | null>(null);
  const [retryToken, setRetryToken] = useState(0);
  const [mode, setMode] = useState<VisualBlockMode>("preview");
  const [lightboxOpen, setLightboxOpen] = useState(false);
  const [blobUrl, setBlobUrl] = useState<string | null>(null);

  const trimmed = code.trim();
  const mermaidConfig = useMemo(() => buildMermaidConfig(isDark), [isDark]);

  // 流式未闭合时不触发 mermaid.render()，避免反复往 body 挂载离屏节点造成视口闪烁。
  useEffect(() => {
    if (isIncomplete || !trimmed) return;

    let cancelled = false;
    const renderId = `mmd-${safeUid}-${retryToken}`;

    setRenderError(null);

    void loadMermaidPlugin()
      .then((plugin) => plugin.getMermaid(mermaidConfig).render(renderId, trimmed))
      .then(({ svg }) => {
        if (!cancelled) setSvgMarkup(svg);
      })
      .catch((err: unknown) => {
        if (!cancelled) {
          setSvgMarkup("");
          setRenderError(err instanceof Error ? err.message : "Mermaid 图表渲染失败");
        }
      })
      .finally(() => {
        if (typeof document !== "undefined") {
          document.getElementById(`d${renderId}`)?.remove();
        }
      });

    return () => {
      cancelled = true;
    };
  }, [trimmed, isIncomplete, mermaidConfig, safeUid, retryToken]);

  useEffect(() => {
    if (!svgMarkup || typeof URL === "undefined" || typeof URL.createObjectURL !== "function") {
      setBlobUrl(null);
      return;
    }
    const serialized = serializeSvgMarkup(svgMarkup);
    const url = URL.createObjectURL(new Blob([serialized], { type: "image/svg+xml;charset=utf-8" }));
    setBlobUrl(url);
    return () => URL.revokeObjectURL(url);
  }, [svgMarkup]);

  const dims = useMemo(() => (svgMarkup ? parseSvgDimensions(svgMarkup) : null), [svgMarkup]);
  const aspectRatio = dims ? dims.width / dims.height : null;

  const handleDownloadMmd = () => {
    if (typeof URL === "undefined" || typeof URL.createObjectURL !== "function") return;
    downloadBlobContent(code, "diagram.mmd", "text/plain;charset=utf-8");
  };

  const previewBody = !isIncomplete && renderError && !svgMarkup ? (
    <div className="space-y-2 rounded-lg border border-destructive/35 bg-destructive-subtle p-3.5 text-xs text-destructive">
      <div className="flex items-center justify-between gap-2">
        <span className="font-medium">Mermaid 图表渲染失败：{renderError}</span>
        <div className="flex shrink-0 items-center gap-1.5">
          {!embedded && (
            <button
              type="button"
              onClick={() => setMode("code")}
              className="inline-flex h-6 items-center rounded-md border border-destructive/35 bg-background px-2 text-[11px] text-foreground hover:bg-muted"
            >
              查看代码
            </button>
          )}
          <button
            type="button"
            onClick={() => setRetryToken((n) => n + 1)}
            className="inline-flex h-6 items-center gap-1 rounded-md border border-destructive/35 bg-background px-2 text-[11px] text-foreground hover:bg-muted"
          >
            <RotateCcw className="size-3" aria-hidden="true" />
            <span>重试</span>
          </button>
        </div>
      </div>
    </div>
  ) : !isIncomplete && svgMarkup ? (
    <button
      type="button"
      disabled={!blobUrl}
      onClick={() => blobUrl && setLightboxOpen(true)}
      aria-label="点击放大查看 Mermaid 图解"
      className="mx-auto block w-full cursor-zoom-in rounded-lg text-center focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2"
    >
      <div
        style={aspectRatio ? { aspectRatio } : undefined}
        className="mx-auto flex w-full items-center justify-center overflow-x-auto thin-scrollbar [&_svg]:mx-auto [&_svg]:h-auto [&_svg]:max-h-[min(70vh,38rem)] [&_svg]:w-auto [&_svg]:max-w-full"
        dangerouslySetInnerHTML={{ __html: svgMarkup }}
      />
    </button>
  ) : (
    <Skeleton className="h-44 w-full rounded-lg" />
  );

  const lightbox = lightboxOpen && blobUrl ? (
    <DiagramLightbox
      open={lightboxOpen}
      onClose={() => setLightboxOpen(false)}
      src={blobUrl}
      alt="Mermaid 图解"
      download={{ url: blobUrl, filename: "diagram.svg" }}
      imageClassName="rounded-lg bg-card p-4"
    />
  ) : null;

  if (embedded) {
    return (
      <figure
        aria-label="Mermaid 图解"
        className="flex h-full min-h-0 flex-col justify-center overflow-auto overscroll-contain bg-background px-6 py-8 thin-scrollbar"
      >
        {previewBody}
        {lightbox}
      </figure>
    );
  }

  return (
    <>
      <VisualBlockFrame
        label="Mermaid"
        ariaLabel="Mermaid 图解"
        code={code}
        highlightLanguage="mermaid"
        mode={mode}
        onModeChange={setMode}
        isIncomplete={isIncomplete}
        statusText={isIncomplete ? "正在绘制矢量图解…" : undefined}
        copyLabel="复制 Mermaid 源码"
        onDownload={() => blobUrl && triggerFileDownload(blobUrl, "diagram.svg")}
        downloadLabel="下载 SVG 文件"
        downloadTitle="下载 .svg"
        downloadDisabled={!blobUrl}
        extraActions={
          <button
            type="button"
            onClick={handleDownloadMmd}
            aria-label="下载 .mmd 源码"
            title="下载 .mmd"
            className="inline-flex h-7 items-center rounded-md px-1.5 font-mono text-[10.5px] text-muted-foreground transition-colors hover:bg-muted hover:text-foreground"
          >
            .mmd
          </button>
        }
        onFullscreen={() => setLightboxOpen(true)}
        fullscreenDisabled={!blobUrl}
        bodyClassName="p-4"
      >
        {previewBody}
      </VisualBlockFrame>

      {lightbox}
    </>
  );
}
