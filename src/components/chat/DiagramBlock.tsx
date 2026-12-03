import { useEffect, useId, useMemo, useState, type ReactNode } from "react";
import { createMermaidPlugin } from "@streamdown/mermaid";
import { Code2, Download, Eye, Maximize2, RotateCcw } from "lucide-react";
import type { CustomRendererProps } from "streamdown";
import Lightbox, { type SlideImage } from "yet-another-react-lightbox";
import DownloadPlugin from "yet-another-react-lightbox/plugins/download";
import Fullscreen from "yet-another-react-lightbox/plugins/fullscreen";
import Zoom from "yet-another-react-lightbox/plugins/zoom";

import { CopyButton } from "@/components/chat/CopyButton";
import { Skeleton } from "@/components/ui/skeleton";
import { useDocumentDarkMode } from "@/hooks/useTheme";
import { triggerFileDownload } from "@/lib/files";
import { cn } from "@/lib/utils";

const mermaidPlugin = createMermaidPlugin();
const LIGHTBOX_PLUGINS = [Zoom, Fullscreen, DownloadPlugin];
const LIGHTBOX_RENDER = { buttonPrev: () => null, buttonNext: () => null };

interface DiagramLightboxProps {
  open: boolean;
  onClose: () => void;
  src: string;
  alt: string;
  download?: SlideImage["download"];
  imageClassName?: string;
}

export function DiagramLightbox({
  open,
  onClose,
  src,
  alt,
  download,
  imageClassName,
}: DiagramLightboxProps) {
  return (
    <Lightbox
      open={open}
      close={onClose}
      slides={[{ src, alt, download }]}
      plugins={LIGHTBOX_PLUGINS}
      carousel={{
        finite: true,
        ...(imageClassName ? { imageProps: { className: imageClassName } } : {}),
      }}
      render={LIGHTBOX_RENDER}
      zoom={{ maxZoomPixelRatio: 5, scrollToZoom: true }}
    />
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

interface DiagramToolbarProps {
  code: string;
  showSource: boolean;
  onToggleSource: () => void;
  sourceAriaLabel: string;
  copyLabel: string;
  blobUrl: string | null;
  onFullscreen: () => void;
  extraAction?: ReactNode;
  className?: string;
}

function DiagramToolbar({
  code,
  showSource,
  onToggleSource,
  sourceAriaLabel,
  copyLabel,
  blobUrl,
  onFullscreen,
  extraAction,
  className,
}: DiagramToolbarProps) {
  return (
    <div
      className={cn(
        "absolute z-10 flex items-center gap-0.5 rounded-lg bg-background/85 px-1 py-0.5 text-xs text-muted-foreground shadow-xs backdrop-blur-xs",
        className,
      )}
    >
      <button
        type="button"
        onClick={onToggleSource}
        aria-label={sourceAriaLabel}
        title={showSource ? "查看图解" : "查看源码"}
        className="inline-flex h-6 items-center gap-1 rounded-md px-2 text-[11.5px] transition-colors hover:bg-muted hover:text-foreground"
      >
        {showSource ? (
          <>
            <Eye className="size-3.5" aria-hidden="true" />
            <span>视图</span>
          </>
        ) : (
          <>
            <Code2 className="size-3.5" aria-hidden="true" />
            <span>源码</span>
          </>
        )}
      </button>
      <CopyButton text={code} label={copyLabel} iconOnly />
      <button
        type="button"
        disabled={!blobUrl}
        onClick={() => blobUrl && triggerFileDownload(blobUrl, "diagram.svg")}
        aria-label="下载 SVG 文件"
        title="下载 .svg"
        className="inline-flex size-7 items-center justify-center rounded-md transition-colors hover:bg-muted hover:text-foreground disabled:opacity-40"
      >
        <Download className="size-3.5" aria-hidden="true" />
      </button>
      {extraAction}
      <button
        type="button"
        disabled={!blobUrl}
        onClick={onFullscreen}
        aria-label="全屏缩放查看图解"
        title="全屏查看"
        className="inline-flex size-7 items-center justify-center rounded-md transition-colors hover:bg-muted hover:text-foreground disabled:opacity-40"
      >
        <Maximize2 className="size-3.5" aria-hidden="true" />
      </button>
    </div>
  );
}

export function SvgDiagramBlock({ code, isIncomplete }: CustomRendererProps) {
  const [showSource, setShowSource] = useState(false);
  const [lightboxOpen, setLightboxOpen] = useState(false);
  const [blobUrl, setBlobUrl] = useState<string | null>(null);

  const trimmed = code.trim();
  const validSvg = !isIncomplete && /<svg[\s>]/i.test(trimmed) && /<\/svg>/i.test(trimmed);
  const dims = useMemo(() => parseSvgDimensions(code), [code]);
  const aspectStyle = dims ? { aspectRatio: `${dims.width} / ${dims.height}` } : undefined;

  useEffect(() => {
    if (!validSvg || typeof URL === "undefined" || typeof URL.createObjectURL !== "function") {
      setBlobUrl(null);
      return;
    }
    const url = URL.createObjectURL(new Blob([code], { type: "image/svg+xml;charset=utf-8" }));
    setBlobUrl(url);
    return () => URL.revokeObjectURL(url);
  }, [code, validSvg]);

  if (isIncomplete) {
    return (
      <figure aria-label="SVG 图解" className="my-4 rounded-xl bg-sidebar/55 p-4">
        <div className="mb-3 flex items-center justify-between text-xs text-muted-foreground">
          <span>正在绘制矢量图解…</span>
        </div>
        <Skeleton style={aspectStyle} className="max-h-[min(65vh,34rem)] min-h-40 w-full rounded-lg" />
      </figure>
    );
  }

  if (!validSvg) {
    return (
      <figure aria-label="SVG 图解源码" className="my-4 rounded-xl bg-sidebar/55 p-3.5">
        <div className="mb-2 flex items-center justify-between text-xs text-muted-foreground">
          <span>SVG 源码（未检测到完整图形节点）</span>
          <CopyButton text={code} label="复制源码" iconOnly />
        </div>
        <pre className="max-h-80 overflow-auto font-mono text-[12px] leading-relaxed text-foreground/90 thin-scrollbar">
          <code>{code}</code>
        </pre>
      </figure>
    );
  }

  return (
    <figure
      aria-label="SVG 图解"
      className="group/diagram relative my-4 rounded-xl bg-transparent px-2 pt-9 pb-3 dark:bg-[#FAF8F4]/95 dark:px-4 dark:pt-10 dark:pb-4"
    >
      <DiagramToolbar
        code={code}
        showSource={showSource}
        onToggleSource={() => setShowSource((v) => !v)}
        sourceAriaLabel={showSource ? "查看渲染图解" : "查看 SVG 源码"}
        copyLabel="复制 SVG 源码"
        blobUrl={blobUrl}
        onFullscreen={() => setLightboxOpen(true)}
        className="top-2 right-2 bg-background/90 dark:bg-card/90"
      />

      {showSource ? (
        <pre className="max-h-96 overflow-auto rounded-lg bg-sidebar/70 p-3.5 font-mono text-[12px] leading-relaxed text-foreground/90 thin-scrollbar">
          <code>{code}</code>
        </pre>
      ) : blobUrl ? (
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
    </figure>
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
  const [showSource, setShowSource] = useState(false);
  const [lightboxOpen, setLightboxOpen] = useState(false);
  const [blobUrl, setBlobUrl] = useState<string | null>(null);

  const trimmed = code.trim();
  const mermaidConfig = useMemo(() => buildMermaidConfig(isDark), [isDark]);

  // 流式未闭合时不触发 mermaid.render()，避免反复往 body 挂载离屏节点造成视口闪烁
  useEffect(() => {
    if (isIncomplete || !trimmed) return;

    let cancelled = false;
    const renderId = `mmd-${safeUid}-${retryToken}`;
    const instance = mermaidPlugin.getMermaid(mermaidConfig);

    setRenderError(null);

    void instance
      .render(renderId, trimmed)
      .then(({ svg }) => {
        if (!cancelled) setSvgMarkup(svg);
      })
      .catch((err: unknown) => {
        if (!cancelled) setRenderError(err instanceof Error ? err.message : "Mermaid 图表渲染失败");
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
    const url = URL.createObjectURL(new Blob([code], { type: "text/plain;charset=utf-8" }));
    triggerFileDownload(url, "diagram.mmd");
    URL.revokeObjectURL(url);
  };

  if (isIncomplete) {
    return (
      <figure aria-label="Mermaid 图解" className="my-4 rounded-xl bg-sidebar/55 p-4">
        <div className="mb-3 flex items-center justify-between text-xs text-muted-foreground">
          <span>正在绘制矢量图解…</span>
          <button
            type="button"
            onClick={() => setShowSource((v) => !v)}
            className="inline-flex h-6 items-center gap-1 rounded-md px-2 text-xs text-muted-foreground transition-colors hover:bg-muted hover:text-foreground"
          >
            <Code2 className="size-3.5" aria-hidden="true" />
            <span>{showSource ? "占位" : "源码"}</span>
          </button>
        </div>
        {showSource ? (
          <pre className="max-h-72 overflow-auto font-mono text-[12px] leading-relaxed text-foreground/90 thin-scrollbar">
            <code>{code}</code>
          </pre>
        ) : (
          <Skeleton className="h-44 w-full rounded-lg" />
        )}
      </figure>
    );
  }

  if (renderError && !svgMarkup) {
    return (
      <div className="my-4 space-y-2 rounded-xl border border-destructive/35 bg-destructive-subtle p-3.5 text-xs text-destructive">
        <div className="flex items-center justify-between gap-2">
          <span className="font-medium">Mermaid 图表渲染失败：{renderError}</span>
          <button
            type="button"
            onClick={() => setRetryToken((n) => n + 1)}
            className="inline-flex h-6 shrink-0 items-center gap-1 rounded-md border border-destructive/35 bg-background px-2 text-[11px] text-foreground hover:bg-muted"
          >
            <RotateCcw className="size-3" aria-hidden="true" />
            <span>重试</span>
          </button>
        </div>
        <details className="text-foreground/80">
          <summary className="cursor-pointer select-none text-[11px] text-muted-foreground">
            查看原始定义
          </summary>
          <pre className="mt-1.5 max-h-48 overflow-auto rounded-md bg-background/85 p-2.5 font-mono text-[11px] thin-scrollbar">
            <code>{code}</code>
          </pre>
        </details>
      </div>
    );
  }

  return (
    <figure
      aria-label="Mermaid 图解"
      className={cn(
        "group/diagram relative",
        embedded
          ? "flex h-full min-h-0 flex-col justify-center overflow-auto overscroll-contain bg-background px-6 py-8 thin-scrollbar"
          : "my-4 rounded-xl bg-card/75 px-4 pt-10 pb-5 dark:bg-card/85",
      )}
    >
      {!embedded && (
        <DiagramToolbar
          code={code}
          showSource={showSource}
          onToggleSource={() => setShowSource((v) => !v)}
          sourceAriaLabel={showSource ? "查看渲染图解" : "查看 Mermaid 源码"}
          copyLabel="复制 Mermaid 源码"
          blobUrl={blobUrl}
          onFullscreen={() => setLightboxOpen(true)}
          className="top-2.5 right-3"
          extraAction={
            <button
              type="button"
              onClick={handleDownloadMmd}
              aria-label="下载 .mmd 源码"
              title="下载 .mmd"
              className="inline-flex h-7 items-center rounded-md px-1.5 font-mono text-[10.5px] transition-colors hover:bg-muted hover:text-foreground"
            >
              .mmd
            </button>
          }
        />
      )}

      {showSource ? (
        <pre className="max-h-96 overflow-auto rounded-lg bg-sidebar/70 p-3.5 font-mono text-[12px] leading-relaxed text-foreground/90 thin-scrollbar">
          <code>{code}</code>
        </pre>
      ) : svgMarkup ? (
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
      )}

      {lightboxOpen && blobUrl && (
        <DiagramLightbox
          open={lightboxOpen}
          onClose={() => setLightboxOpen(false)}
          src={blobUrl}
          alt="Mermaid 图解"
          download={{ url: blobUrl, filename: "diagram.svg" }}
          imageClassName="rounded-lg bg-card p-4"
        />
      )}
    </figure>
  );
}
