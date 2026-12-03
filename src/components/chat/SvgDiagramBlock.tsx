import { useEffect, useState } from "react";
import { Code2, Download, Eye, Maximize2 } from "lucide-react";
import type { CustomRendererProps } from "streamdown";
import Lightbox from "yet-another-react-lightbox";
import DownloadPlugin from "yet-another-react-lightbox/plugins/download";
import Fullscreen from "yet-another-react-lightbox/plugins/fullscreen";
import Zoom from "yet-another-react-lightbox/plugins/zoom";

import { CopyButton } from "@/components/chat/CopyButton";
import { Skeleton } from "@/components/ui/skeleton";

const LIGHTBOX_PLUGINS = [Zoom, Fullscreen, DownloadPlugin];
const LIGHTBOX_RENDER = { buttonPrev: () => null, buttonNext: () => null };

function hasCompleteSvg(code: string): boolean {
  const trimmed = code.trim();
  return /<svg[\s>]/i.test(trimmed) && /<\/svg>/i.test(trimmed);
}

export function SvgDiagramBlock({ code, isIncomplete }: CustomRendererProps) {
  const [showSource, setShowSource] = useState(false);
  const [lightboxOpen, setLightboxOpen] = useState(false);
  const [blobUrl, setBlobUrl] = useState<string | null>(null);

  const validSvg = !isIncomplete && hasCompleteSvg(code);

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
      <div className="my-3 overflow-hidden rounded-xl border border-border bg-card">
        <div className="flex h-9 items-center justify-between border-b border-border bg-sidebar px-3 text-xs text-muted-foreground">
          <span className="font-medium">SVG 图解</span>
          <span>正在绘制矢量图解…</span>
        </div>
        <div className="space-y-2.5 p-4">
          <Skeleton className="h-36 w-full rounded-lg" />
        </div>
      </div>
    );
  }

  if (!validSvg) {
    return (
      <div className="my-3 overflow-hidden rounded-xl border border-border bg-card">
        <div className="flex h-9 items-center justify-between border-b border-border bg-sidebar px-3 text-xs text-muted-foreground">
          <span>SVG 源码（未检测到完整图形节点）</span>
          <CopyButton text={code} label="复制源码" iconOnly />
        </div>
        <pre className="max-h-80 overflow-auto p-3.5 font-mono text-[12px] leading-relaxed text-foreground/90 thin-scrollbar">
          <code>{code}</code>
        </pre>
      </div>
    );
  }

  const handleDownloadSvg = () => {
    if (!blobUrl) return;
    const link = document.createElement("a");
    link.href = blobUrl;
    link.download = "diagram.svg";
    document.body.appendChild(link);
    link.click();
    link.remove();
  };

  return (
    <div className="my-3 overflow-hidden rounded-xl border border-border bg-card">
      <div className="flex h-9 items-center justify-between gap-2 border-b border-border bg-sidebar px-3 text-xs text-muted-foreground">
        <span className="font-medium text-foreground/85">SVG 图解</span>
        <div className="flex items-center gap-0.5">
          <button
            type="button"
            onClick={() => setShowSource((v) => !v)}
            aria-label={showSource ? "查看渲染图解" : "查看 SVG 源码"}
            title={showSource ? "查看渲染图解" : "查看源码"}
            className="inline-flex h-7 items-center gap-1 rounded-md px-2 text-xs text-muted-foreground transition-colors hover:bg-muted hover:text-foreground"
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
          <CopyButton text={code} label="复制 SVG 源码" iconOnly />
          <button
            type="button"
            disabled={!blobUrl}
            onClick={handleDownloadSvg}
            aria-label="下载 SVG 文件"
            title="下载 .svg"
            className="inline-flex size-7 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-muted hover:text-foreground disabled:opacity-40"
          >
            <Download className="size-3.5" aria-hidden="true" />
          </button>
          <button
            type="button"
            disabled={!blobUrl}
            onClick={() => setLightboxOpen(true)}
            aria-label="全屏缩放查看图解"
            title="全屏查看"
            className="inline-flex size-7 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-muted hover:text-foreground disabled:opacity-40"
          >
            <Maximize2 className="size-3.5" aria-hidden="true" />
          </button>
        </div>
      </div>

      {showSource ? (
        <pre className="max-h-96 overflow-auto p-3.5 font-mono text-[12px] leading-relaxed text-foreground/90 thin-scrollbar">
          <code>{code}</code>
        </pre>
      ) : (
        <div className="diagram-light-surface flex items-center justify-center p-4">
          {blobUrl ? (
            <button
              type="button"
              onClick={() => setLightboxOpen(true)}
              aria-label="点击放大查看 SVG 图解"
              className="block max-w-full cursor-zoom-in rounded-lg transition-opacity hover:opacity-95"
            >
              <img
                src={blobUrl}
                alt="矢量图解"
                className="max-h-[min(70vh,36rem)] w-auto max-w-full object-contain"
              />
            </button>
          ) : (
            <Skeleton className="h-36 w-full rounded-lg" />
          )}
        </div>
      )}

      {lightboxOpen && blobUrl && (
        <Lightbox
          open={lightboxOpen}
          close={() => setLightboxOpen(false)}
          slides={[{ src: blobUrl, alt: "矢量图解", download: { url: blobUrl, filename: "diagram.svg" } }]}
          plugins={LIGHTBOX_PLUGINS}
          carousel={{
            finite: true,
            imageProps: { className: "diagram-light-surface rounded-lg p-3" },
          }}
          render={LIGHTBOX_RENDER}
          zoom={{ maxZoomPixelRatio: 5, scrollToZoom: true }}
        />
      )}
    </div>
  );
}
