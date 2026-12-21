// DiagramBlock.tsx 渲染对话中的 HTML / SVG / Mermaid 可视化图解块，统一通过 workspaceStore 调度居中展开与画布模式。
import { lazy, Suspense, useEffect, useId, useMemo, useState } from "react";
import {
  ExternalLink,
  Moon,
  RotateCcw,
  RotateCw,
  Sparkles,
  Sun,
} from "lucide-react";
import type { CustomRendererProps } from "streamdown";

import type { DiagramLightboxProps } from "@/components/chat/DiagramLightbox";
import { HtmlSandboxFrame } from "@/components/chat/HtmlSandboxFrame";
import {
  VisualBlockFrame,
  type VisualBlockMode,
} from "@/components/chat/VisualBlockFrame";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { useTheme } from "@/hooks/useTheme";
import { downloadBlobContent, triggerFileDownload } from "@/lib/files";
import {
  downloadHtmlDiagram,
  extractHtmlDiagramTitle,
  isVisualHtml,
  nextCanvasTheme,
  openHtmlInNewTab,
  type HtmlCanvasTheme,
} from "@/lib/htmlDiagram";
import { useWorkspaceStore } from "@/stores/workspaceStore";

const LazyDiagramLightbox = lazy(() => import("@/components/chat/DiagramLightbox"));

type MermaidPlugin = ReturnType<typeof import("@streamdown/mermaid").createMermaidPlugin>;
let mermaidPluginPromise: Promise<MermaidPlugin> | null = null;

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
          background: "#30302E",
          primaryColor: "#3A3936",
          primaryTextColor: "#FAF9F5",
          primaryBorderColor: "#D97757",
          secondaryColor: "#3A2922",
          secondaryTextColor: "#FAF9F5",
          secondaryBorderColor: "#B86043",
          tertiaryColor: "#262624",
          tertiaryTextColor: "#FAF9F5",
          tertiaryBorderColor: "#4D4C47",
          lineColor: "#A6A49B",
          textColor: "#FAF9F5",
          nodeBorder: "#D97757",
          clusterBkg: "#1F1E1D",
          clusterBorder: "#3E3D39",
          edgeLabelBackground: "#30302E",
        }
      : {
          darkMode: false,
          background: "#FFFFFF",
          primaryColor: "#F5F4EE",
          primaryTextColor: "#141413",
          primaryBorderColor: "#C15F3C",
          secondaryColor: "#F9EFEA",
          secondaryTextColor: "#141413",
          secondaryBorderColor: "#E2A993",
          tertiaryColor: "#FAF9F5",
          tertiaryTextColor: "#141413",
          tertiaryBorderColor: "#D5D2C6",
          lineColor: "#5E5D59",
          textColor: "#141413",
          nodeBorder: "#C15F3C",
          clusterBkg: "#F5F4EE",
          clusterBorder: "#D5D2C6",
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

/** Gemini 风格流式构建态占位卡：展示实时代码行数与末尾代码脉动，完成后平滑切入交互画布。 */
function HtmlStreamingPlaceholder({
  code,
  title,
}: {
  code: string;
  title: string | null;
}) {
  const lines = code.split("\n");
  const tailLines = lines.slice(-3).join("\n").trim();

  return (
    <div className="space-y-3 p-5">
      <div className="flex items-center justify-between gap-3">
        <div className="flex min-w-0 items-center gap-2.5">
          <span className="flex size-7 shrink-0 items-center justify-center rounded-xl bg-accent-soft text-accent">
            <Sparkles className="size-3.5 animate-pulse" aria-hidden="true" />
          </span>
          <div className="min-w-0">
            <p className="truncate font-serif text-[13.5px] font-medium text-foreground">
              {title ?? "正在编排交互式图解…"}
            </p>
            <p className="text-[11.5px] text-muted-foreground">
              完成后将自动渲染交互沙箱与暗亮主题适配
            </p>
          </div>
        </div>
        <span className="shrink-0 font-mono text-[11px] tabular-nums text-muted-foreground">
          {lines.length} 行
        </span>
      </div>

      <div className="grid gap-2 sm:grid-cols-3">
        <Skeleton className="h-14 rounded-xl bg-secondary/75" />
        <Skeleton className="h-14 rounded-xl bg-secondary/60" />
        <Skeleton className="h-14 rounded-xl bg-secondary/45" />
      </div>

      {tailLines && (
        <pre className="m-0 overflow-hidden rounded-xl border border-border/60 bg-sidebar/70 px-3 py-2 font-mono text-[11px] leading-relaxed text-muted-foreground/80 [mask-image:linear-gradient(to_bottom,black_55%,transparent)]">
          <code>{tailLines}</code>
        </pre>
      )}
    </div>
  );
}

/** 渲染内联 HTML 交互图解块：默认居中展开，开启画布模式时走工作台右侧分屏画布。 */
export function HtmlDiagramBlock({ code, isIncomplete }: CustomRendererProps) {
  const { isDark } = useTheme();
  const canvasEnabled = useWorkspaceStore((s) => s.canvasEnabled);
  const openHtmlArtifact = useWorkspaceStore((s) => s.openHtmlArtifact);
  const visual = useMemo(() => isVisualHtml(code), [code]);
  const extractedTitle = useMemo(() => (visual ? extractHtmlDiagramTitle(code) : null), [code, visual]);
  const [userMode, setUserMode] = useState<VisualBlockMode | null>(null);
  const [canvasTheme, setCanvasTheme] = useState<HtmlCanvasTheme>("auto");
  const [reloadKey, setReloadKey] = useState(0);

  const mode: VisualBlockMode = userMode ?? (visual ? "preview" : "code");
  const trimmed = code.trim();
  const canRenderPreview = !isIncomplete && trimmed.length > 0;
  const effectiveDark = canvasTheme === "auto" ? isDark : canvasTheme === "dark";
  const resolvedTitle = extractedTitle ?? "HTML 交互图解";

  const handleDownloadHtml = () => downloadHtmlDiagram(code, extractedTitle, effectiveDark);
  const handleExpand = () =>
    openHtmlArtifact({ title: resolvedTitle, code, initialTheme: canvasTheme });

  const themeToggleLabel = effectiveDark ? "切换为浅色预览画布" : "切换为深色预览画布";

  return (
    <VisualBlockFrame
      label={visual ? "HTML 图解" : "HTML"}
      title={extractedTitle}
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
      onExpand={handleExpand}
      expandVariant={canvasEnabled ? "canvas" : "centered"}
      expandDisabled={!canRenderPreview}
      extraActions={
        mode === "preview" && canRenderPreview ? (
          <>
            <Button
              type="button"
              variant="ghost"
              size="icon-xs"
              onClick={() => setCanvasTheme((prev) => nextCanvasTheme(prev, isDark))}
              aria-label={themeToggleLabel}
              title={themeToggleLabel}
              className="text-muted-foreground hover:text-foreground"
            >
              {effectiveDark ? (
                <Sun className="size-3.5" aria-hidden="true" />
              ) : (
                <Moon className="size-3.5" aria-hidden="true" />
              )}
            </Button>
            <Button
              type="button"
              variant="ghost"
              size="icon-xs"
              onClick={() => setReloadKey((n) => n + 1)}
              aria-label="重置 HTML 沙箱"
              title="重新运行"
              className="text-muted-foreground hover:text-foreground"
            >
              <RotateCw className="size-3.5" aria-hidden="true" />
            </Button>
            <Button
              type="button"
              variant="ghost"
              size="icon-xs"
              onClick={() => openHtmlInNewTab(code, effectiveDark)}
              aria-label="在新标签页中打开 HTML"
              title="新标签页打开"
              className="hidden text-muted-foreground hover:text-foreground sm:inline-flex"
            >
              <ExternalLink className="size-3.5" aria-hidden="true" />
            </Button>
          </>
        ) : null
      }
    >
      {isIncomplete ? (
        <HtmlStreamingPlaceholder code={code} title={extractedTitle} />
      ) : (
        <HtmlSandboxFrame
          code={code}
          title={resolvedTitle}
          strictCsp
          autoHeight
          canvasTheme={canvasTheme}
          reloadKey={reloadKey}
          onSwitchToCode={() => setUserMode("code")}
          onReload={() => setReloadKey((n) => n + 1)}
          onExpand={handleExpand}
        />
      )}
    </VisualBlockFrame>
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
        onExpand={() => setLightboxOpen(true)}
        expandDisabled={!blobUrl}
        bodyClassName="bg-transparent p-4 dark:bg-white/95"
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
  const { isDark } = useTheme();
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
            <Button type="button" variant="outline" size="xs" onClick={() => setMode("code")} className="h-6">
              查看代码
            </Button>
          )}
          <Button type="button" variant="outline" size="xs" onClick={() => setRetryToken((n) => n + 1)} className="h-6">
            <RotateCcw className="size-3" aria-hidden="true" />
            <span>重试</span>
          </Button>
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
          <Button
            type="button"
            variant="ghost"
            size="xs"
            onClick={handleDownloadMmd}
            aria-label="下载 .mmd 源码"
            title="下载 .mmd"
            className="px-1.5 font-mono text-[10.5px] text-muted-foreground hover:text-foreground"
          >
            .mmd
          </Button>
        }
        onExpand={() => setLightboxOpen(true)}
        expandDisabled={!blobUrl}
        bodyClassName="p-4"
      >
        {previewBody}
      </VisualBlockFrame>

      {lightbox}
    </>
  );
}
