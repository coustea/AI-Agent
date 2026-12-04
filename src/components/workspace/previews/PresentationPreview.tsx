import { useCallback, useEffect, useRef, useState, type MouseEvent } from "react";
import {
  RECOMMENDED_ZIP_LIMITS,
  PptxViewer,
  resolvePptxPackageWorkerUrl,
  type PptxSlideSize,
} from "@file-viewer/pptx";
import { resolveFileViewerCopiedAssetUrl } from "@file-viewer/core";
import {
  ChevronLeft,
  ChevronRight,
  Minimize2,
  Minus,
  PanelLeft,
  Play,
  Plus,
} from "lucide-react";

import { Button } from "@/components/ui/button";
import { PreviewStatus } from "@/components/workspace/previews/PreviewStatus";
import { TOOLBAR_FOCUSGROUP_ATTRS, useToolbarFocus } from "@/hooks/useToolbarFocus";
import { cn } from "@/lib/utils";

type PresentationViewMode = "single" | "scroll";

interface SlideOutlineItem {
  slideNumber: number;
  title: string;
}

export interface PresentationPreviewProps {
  file: File;
  onDownload?: () => void;
}

const ZOOM_MIN = 50;
const ZOOM_MAX = 200;
const ZOOM_STEP = 15;
const MAX_OUTLINE_TITLE_CHARS = 36;

/** 从单页幻灯片 DOM 中提取最具代表性的标题文本，缺省回退至页码标题。 */
export function extractSlideTitle(slideEl: Element, slideNumber: number): string {
  const candidates = Array.from(slideEl.querySelectorAll("p, span, div, h1, h2, h3, h4, li, td, text"));
  const blocks = candidates.length > 0 ? candidates : [slideEl];
  let bestText = "";
  let bestScore = -1;

  for (const node of blocks) {
    // 跳过大容器重复统计，仅取最内层有直接文本的元素或不含子块的元素
    if (node !== slideEl && node.querySelector("p, div, h1, h2, h3, h4, li")) continue;
    const raw = (node.textContent ?? "").replace(/\s+/g, " ").trim();
    if (!raw || /^\d+$/.test(raw) || raw.length < 2) continue;

    let fontSize = 14;
    if (typeof window !== "undefined" && typeof window.getComputedStyle === "function") {
      const parsed = parseFloat(window.getComputedStyle(node).fontSize);
      if (Number.isFinite(parsed) && parsed > 0) fontSize = parsed;
    } else if (node instanceof HTMLElement && node.style.fontSize) {
      const parsed = parseFloat(node.style.fontSize);
      if (Number.isFinite(parsed) && parsed > 0) fontSize = parsed;
    }

    // 偏向字号更大、长度适中而非整段正文的高权重文本
    const lengthBonus = raw.length <= 42 ? 4 : 0;
    const score = fontSize * 10 + lengthBonus;
    if (score > bestScore) {
      bestScore = score;
      bestText = raw;
    }
  }

  if (!bestText) return `第 ${slideNumber} 页`;
  return bestText.length > MAX_OUTLINE_TITLE_CHARS
    ? `${bestText.slice(0, MAX_OUTLINE_TITLE_CHARS)}…`
    : bestText;
}

function isEditableTarget(target: EventTarget | null): boolean {
  if (!(target instanceof Element)) return false;
  return Boolean(
    target.closest('input, textarea, select, [contenteditable="true"], [contenteditable=""]'),
  );
}

/** 专属 PPTX 演示文稿预览器：2D 自适应缩放、单页/连续视图、大纲目录与沉浸放映。 */
export default function PresentationPreview({ file, onDownload }: PresentationPreviewProps) {
  const fullscreenRootRef = useRef<HTMLDivElement>(null);
  const stageRef = useRef<HTMLDivElement>(null);
  const mountRef = useRef<HTMLDivElement>(null);
  const viewerRef = useRef<PptxViewer | null>(null);
  const slideSizeRef = useRef<{ width: number; height: number } | null>(null);
  const slidesRef = useRef<HTMLElement[]>([]);
  const hidePillTimerRef = useRef<number | null>(null);
  const toolbarRef = useToolbarFocus<HTMLDivElement>();

  const [status, setStatus] = useState<"loading" | "ready" | "error">("loading");
  const [error, setError] = useState<string | null>(null);
  const [viewMode, setViewMode] = useState<PresentationViewMode>("single");
  const [currentSlide, setCurrentSlide] = useState(1);
  const [outline, setOutline] = useState<SlideOutlineItem[]>([]);
  const [zoom, setZoom] = useState(100);
  const [showOutline, setShowOutline] = useState(() =>
    typeof window !== "undefined" ? window.innerWidth >= 900 : true,
  );
  const [isFullscreen, setIsFullscreen] = useState(false);
  const [showFullscreenHud, setShowFullscreenHud] = useState(true);

  const totalSlides = outline.length;

  const applyScale = useCallback(() => {
    const viewer = viewerRef.current;
    const stage = stageRef.current;
    if (!viewer || !stage) return;

    const dims = viewer.slideDimensions ?? slideSizeRef.current;
    const activeSlideEl = slidesRef.current[currentSlide - 1];
    const slideW = dims?.width || activeSlideEl?.offsetWidth || 0;
    const slideH = dims?.height || activeSlideEl?.offsetHeight || 0;
    if (!slideW || !slideH) return;

    const effectiveMode: PresentationViewMode = isFullscreen ? "single" : viewMode;
    let fitScale: number;
    if (effectiveMode === "single") {
      const padX = isFullscreen ? 32 : 48;
      const padY = isFullscreen ? 48 : 40;
      const availW = Math.max(200, stage.clientWidth - padX);
      const availH = Math.max(160, stage.clientHeight - padY);
      fitScale = Math.min(availW / slideW, availH / slideH);
    } else {
      const availW = Math.max(200, stage.clientWidth - 48);
      fitScale = Math.min(1.15, availW / slideW);
    }

    const effectivePercent = Math.min(300, Math.max(25, fitScale * (zoom / 100) * 100));
    void viewer.setZoom(effectivePercent);
  }, [currentSlide, isFullscreen, viewMode, zoom]);

  const bumpFullscreenHud = useCallback(() => {
    setShowFullscreenHud(true);
    if (hidePillTimerRef.current !== null) {
      window.clearTimeout(hidePillTimerRef.current);
    }
    hidePillTimerRef.current = window.setTimeout(() => {
      setShowFullscreenHud(false);
    }, 3000);
  }, []);

  // 打开并解析 PPTX
  useEffect(() => {
    const mountEl = mountRef.current;
    if (!mountEl) return;

    const ctrl = new AbortController();
    let disposed = false;
    let localViewer: PptxViewer | null = null;

    setStatus("loading");
    setError(null);
    setCurrentSlide(1);
    setOutline([]);
    setZoom(100);
    slideSizeRef.current = null;
    slidesRef.current = [];
    mountEl.replaceChildren();

    const open = async () => {
      try {
        const buffer = await file.arrayBuffer();
        if (ctrl.signal.aborted || disposed) return;

        const workerUrl =
          resolvePptxPackageWorkerUrl() ||
          (await resolveFileViewerCopiedAssetUrl(
            document,
            "office-presentation",
            "pptx-worker",
            ctrl.signal,
          ));
        if (ctrl.signal.aborted || disposed) return;

        localViewer = await PptxViewer.open(buffer, mountEl, {
          fitMode: "none",
          lazySlides: false,
          lazyMedia: false,
          workerUrl,
          zipLimits: RECOMMENDED_ZIP_LIMITS,
          onSlideSize: (size: PptxSlideSize) => {
            const w = Number(size?.width);
            const h = Number(size?.height);
            if (Number.isFinite(w) && w > 0 && Number.isFinite(h) && h > 0) {
              slideSizeRef.current = { width: w, height: h };
            }
          },
          onRenderComplete: () => {
            if (disposed || ctrl.signal.aborted || !localViewer) return;
            const slideEls = Array.from(
              localViewer.content.querySelectorAll<HTMLElement>(":scope > .slide"),
            );
            slidesRef.current = slideEls;
            const items: SlideOutlineItem[] = slideEls.map((el, idx) => {
              const slideNumber = idx + 1;
              el.dataset.slideNumber = String(slideNumber);
              if (slideNumber === 1) {
                el.dataset.activeSlide = "true";
              } else {
                delete el.dataset.activeSlide;
              }
              return { slideNumber, title: extractSlideTitle(el, slideNumber) };
            });
            setOutline(items);
            setCurrentSlide(1);
            setStatus("ready");
          },
          onError: (err: unknown) => {
            if (disposed || ctrl.signal.aborted) return;
            const msg =
              err && typeof err === "object" && "message" in err && typeof err.message === "string"
                ? err.message
                : err instanceof Error
                  ? err.message
                  : "PPTX 演示文稿解析失败，请下载后使用本地应用打开。";
            setError(msg);
            setStatus("error");
          },
        });

        if (disposed || ctrl.signal.aborted) {
          localViewer.destroy();
          return;
        }
        viewerRef.current = localViewer;
      } catch (err) {
        if (disposed || ctrl.signal.aborted) return;
        const msg =
          err instanceof Error ? err.message : "PPTX 演示文稿加载失败，请下载后使用本地应用打开。";
        setError(msg);
        setStatus("error");
      }
    };

    void open();

    return () => {
      disposed = true;
      ctrl.abort();
      viewerRef.current?.destroy();
      viewerRef.current = null;
      localViewer?.destroy();
      slidesRef.current = [];
      mountEl.replaceChildren();
    };
  }, [file]);

  // 同步当前激活幻灯片 DOM 标记，并在变更或舞台尺寸变化时重算 2D 缩放
  useEffect(() => {
    const slides = slidesRef.current;
    slides.forEach((el, idx) => {
      if (idx + 1 === currentSlide) {
        el.dataset.activeSlide = "true";
      } else {
        delete el.dataset.activeSlide;
      }
    });

    if (status !== "ready") return;
    applyScale();
  }, [status, currentSlide, viewMode, zoom, isFullscreen, showOutline, applyScale]);

  useEffect(() => {
    const stage = stageRef.current;
    if (!stage || typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver(() => {
      if (status === "ready") applyScale();
    });
    ro.observe(stage);
    return () => ro.disconnect();
  }, [status, applyScale]);

  // 连续模式下跟踪视口内主幻灯片
  useEffect(() => {
    if (status !== "ready" || viewMode !== "scroll" || isFullscreen) return;
    const stage = stageRef.current;
    const slides = slidesRef.current;
    if (!stage || slides.length === 0 || typeof IntersectionObserver === "undefined") return;

    const ratios = new Map<Element, number>();
    const io = new IntersectionObserver(
      (entries) => {
        for (const entry of entries) {
          ratios.set(entry.target, entry.intersectionRatio);
        }
        let bestSlide = 0;
        let bestRatio = 0;
        slides.forEach((el, idx) => {
          const r = ratios.get(el) ?? 0;
          if (r > bestRatio) {
            bestRatio = r;
            bestSlide = idx + 1;
          }
        });
        if (bestSlide > 0) setCurrentSlide(bestSlide);
      },
      { root: stage, threshold: [0.15, 0.4, 0.7] },
    );

    slides.forEach((el) => io.observe(el));
    return () => io.disconnect();
  }, [status, viewMode, isFullscreen]);

  // 监听原生全屏变更
  useEffect(() => {
    const onFullscreenChange = () => {
      const active = document.fullscreenElement === fullscreenRootRef.current;
      setIsFullscreen(active);
      if (active) {
        bumpFullscreenHud();
      } else if (hidePillTimerRef.current !== null) {
        window.clearTimeout(hidePillTimerRef.current);
        hidePillTimerRef.current = null;
      }
    };
    document.addEventListener("fullscreenchange", onFullscreenChange);
    return () => {
      document.removeEventListener("fullscreenchange", onFullscreenChange);
      if (hidePillTimerRef.current !== null) {
        window.clearTimeout(hidePillTimerRef.current);
      }
    };
  }, [bumpFullscreenHud]);

  const goToSlide = useCallback(
    (slideNumber: number) => {
      if (totalSlides === 0) return;
      const next = Math.min(totalSlides, Math.max(1, slideNumber));
      setCurrentSlide(next);
      if (viewMode === "scroll" && !isFullscreen) {
        const targetEl = slidesRef.current[next - 1];
        targetEl?.scrollIntoView({ behavior: "smooth", block: "center" });
      }
      if (stageRef.current && (viewMode === "single" || isFullscreen)) {
        stageRef.current.scrollTo({ top: 0, left: 0 });
      }
    },
    [isFullscreen, totalSlides, viewMode],
  );

  const toggleFullscreen = useCallback(async () => {
    const root = fullscreenRootRef.current;
    if (!root) return;
    try {
      if (document.fullscreenElement === root) {
        await document.exitFullscreen();
      } else if (root.requestFullscreen) {
        await root.requestFullscreen();
      }
    } catch {
      // 忽略浏览器权限策略限制导致的 requestFullscreen 拒绝
    }
  }, []);

  const zoomOut = useCallback(() => setZoom((z) => Math.max(ZOOM_MIN, z - ZOOM_STEP)), []);
  const zoomIn = useCallback(() => setZoom((z) => Math.min(ZOOM_MAX, z + ZOOM_STEP)), []);
  const zoomReset = useCallback(() => setZoom(100), []);

  // 快捷键控制
  useEffect(() => {
    if (status !== "ready") return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.altKey || event.ctrlKey || event.metaKey || isEditableTarget(event.target)) return;
      const inSingle = isFullscreen || viewMode === "single";

      switch (event.key) {
        case "ArrowLeft":
        case "ArrowUp":
        case "PageUp":
          if (inSingle) {
            event.preventDefault();
            goToSlide(currentSlide - 1);
          }
          break;
        case "ArrowRight":
        case "ArrowDown":
        case "PageDown":
        case " ":
          if (inSingle) {
            event.preventDefault();
            goToSlide(currentSlide + 1);
          }
          break;
        case "Home":
          if (inSingle) {
            event.preventDefault();
            goToSlide(1);
          }
          break;
        case "End":
          if (inSingle) {
            event.preventDefault();
            goToSlide(totalSlides);
          }
          break;
        case "F5":
        case "p":
        case "P":
          event.preventDefault();
          void toggleFullscreen();
          break;
        case "=":
        case "+":
          event.preventDefault();
          zoomIn();
          break;
        case "-":
          event.preventDefault();
          zoomOut();
          break;
        case "0":
          event.preventDefault();
          zoomReset();
          break;
        default:
          break;
      }
    };

    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [
    currentSlide,
    goToSlide,
    isFullscreen,
    status,
    toggleFullscreen,
    totalSlides,
    viewMode,
    zoomIn,
    zoomOut,
    zoomReset,
  ]);

  const handleStageClick = (event: MouseEvent<HTMLDivElement>) => {
    if (!isFullscreen) return;
    if (event.target instanceof Element && event.target.closest("button")) return;
    const bounds = event.currentTarget.getBoundingClientRect();
    const ratio = (event.clientX - bounds.left) / (bounds.width || 1);
    bumpFullscreenHud();
    if (ratio < 0.2) {
      goToSlide(currentSlide - 1);
    } else {
      goToSlide(currentSlide + 1);
    }
  };

  const progressPct = totalSlides > 0 ? (currentSlide / totalSlides) * 100 : 0;
  const effectiveMode: PresentationViewMode = isFullscreen ? "single" : viewMode;

  return (
    <div
      ref={fullscreenRootRef}
      onMouseMove={isFullscreen ? bumpFullscreenHud : undefined}
      className={cn(
        "relative flex h-full w-full flex-col overflow-hidden transition-colors duration-150",
        isFullscreen ? "bg-[#0D0D0C]" : "bg-sidebar",
      )}
    >
      {/* 上半部分：可选大纲边栏 + 沉降演示舞台 */}
      <div className="relative flex min-h-0 flex-1 overflow-hidden">
        {status === "ready" && showOutline && !isFullscreen && totalSlides > 1 && (
          <>
            <div
              className="fixed inset-0 z-10 bg-black/20 md:hidden"
              onClick={() => setShowOutline(false)}
              aria-hidden="true"
            />
            <aside
              aria-label="幻灯片目录"
              className="absolute inset-y-0 left-0 z-20 flex w-60 shrink-0 flex-col border-r border-border/70 bg-card/95 shadow-lg backdrop-blur-sm md:static md:w-52 md:bg-card/75 md:shadow-none md:backdrop-blur-none"
            >
              <div className="flex shrink-0 items-center justify-between border-b border-border/70 px-3 py-2.5">
                <span className="text-xs font-medium text-foreground">幻灯片目录</span>
                <span className="font-mono text-[11px] tabular-nums text-muted-foreground">
                  {totalSlides} 页
                </span>
              </div>
              <nav className="thin-scrollbar flex-1 space-y-0.5 overflow-y-auto overscroll-contain p-2">
                {outline.map((item) => {
                  const active = item.slideNumber === currentSlide;
                  return (
                    <button
                      key={item.slideNumber}
                      type="button"
                      aria-current={active ? "page" : undefined}
                      onClick={() => {
                        goToSlide(item.slideNumber);
                        if (window.innerWidth < 768) setShowOutline(false);
                      }}
                      className={cn(
                        "flex w-full items-start gap-2 rounded-lg border px-2 py-1.5 text-left text-xs transition-colors duration-150",
                        active
                          ? "border-accent/30 bg-accent-soft font-medium text-accent"
                          : "border-transparent text-muted-foreground hover:bg-muted/70 hover:text-foreground",
                      )}
                    >
                      <span
                        className={cn(
                          "mt-px shrink-0 font-mono text-[11px] tabular-nums",
                          active ? "text-accent" : "text-muted-foreground/75",
                        )}
                      >
                        {String(item.slideNumber).padStart(2, "0")}
                      </span>
                      <span className="line-clamp-2 leading-snug">{item.title}</span>
                    </button>
                  );
                })}
              </nav>
            </aside>
          </>
        )}

        <div className="group/stage relative flex min-w-0 flex-1 overflow-hidden">
          <div
            ref={stageRef}
            data-view={effectiveMode}
            data-fullscreen={isFullscreen ? "true" : "false"}
            onClick={handleStageClick}
            className={cn(
              "pptx-stage thin-scrollbar flex-1 overflow-auto overscroll-contain px-4 py-5 sm:px-6",
              effectiveMode === "single" ? "flex" : "block",
              status !== "ready" && "pointer-events-none opacity-0",
            )}
          >
            <div ref={mountRef} className="pptx-mount" />
          </div>

          {status === "loading" && (
            <div className="absolute inset-0 flex flex-col items-center justify-center gap-3 p-6">
              <div className="aspect-video w-full max-w-[780px] animate-pulse rounded-xl border border-border/60 bg-card/85 shadow-sm" />
              <span className="text-xs text-muted-foreground">正在解析演示文稿…</span>
            </div>
          )}

          {status === "error" && error && (
            <div className="absolute inset-0 bg-sidebar">
              <PreviewStatus kind="error" message={error} onDownload={onDownload} />
            </div>
          )}

          {/* 单页模式两侧浮动翻页钮（仅桌面 hover 时显现） */}
          {status === "ready" && effectiveMode === "single" && !isFullscreen && totalSlides > 1 && (
            <>
              <button
                type="button"
                aria-label="上一页"
                aria-disabled={currentSlide <= 1}
                onClick={() => {
                  if (currentSlide > 1) goToSlide(currentSlide - 1);
                }}
                className={cn(
                  "absolute top-1/2 left-3 z-10 hidden size-9 -translate-y-1/2 items-center justify-center rounded-full border border-border/80 bg-card/85 text-foreground shadow-sm backdrop-blur-sm transition-[opacity,transform,background-color] duration-150 sm:flex",
                  "opacity-0 group-hover/stage:opacity-100 focus-visible:opacity-100",
                  currentSlide <= 1
                    ? "cursor-default opacity-0! pointer-events-none"
                    : "hover:bg-card active:scale-95",
                )}
              >
                <ChevronLeft className="size-4" aria-hidden="true" />
              </button>
              <button
                type="button"
                aria-label="下一页"
                aria-disabled={currentSlide >= totalSlides}
                onClick={() => {
                  if (currentSlide < totalSlides) goToSlide(currentSlide + 1);
                }}
                className={cn(
                  "absolute top-1/2 right-3 z-10 hidden size-9 -translate-y-1/2 items-center justify-center rounded-full border border-border/80 bg-card/85 text-foreground shadow-sm backdrop-blur-sm transition-[opacity,transform,background-color] duration-150 sm:flex",
                  "opacity-0 group-hover/stage:opacity-100 focus-visible:opacity-100",
                  currentSlide >= totalSlides
                    ? "cursor-default opacity-0! pointer-events-none"
                    : "hover:bg-card active:scale-95",
                )}
              >
                <ChevronRight className="size-4" aria-hidden="true" />
              </button>
            </>
          )}

          {/* 沉浸全屏放映底部暗色毛玻璃胶囊 */}
          {isFullscreen && status === "ready" && (
            <div
              className={cn(
                "absolute bottom-5 left-1/2 z-30 flex -translate-x-1/2 items-center gap-1.5 rounded-full border border-white/15 bg-black/75 px-3 py-1.5 text-white shadow-2xl backdrop-blur-md transition-opacity duration-200",
                showFullscreenHud
                  ? "opacity-100"
                  : "pointer-events-none opacity-0 focus-within:pointer-events-auto focus-within:opacity-100",
              )}
            >
              <button
                type="button"
                aria-label="上一页"
                aria-disabled={currentSlide <= 1}
                onClick={() => {
                  if (currentSlide > 1) goToSlide(currentSlide - 1);
                  bumpFullscreenHud();
                }}
                className={cn(
                  "flex size-7 items-center justify-center rounded-full transition-colors",
                  currentSlide <= 1 ? "cursor-not-allowed opacity-35" : "hover:bg-white/15 active:scale-95",
                )}
              >
                <ChevronLeft className="size-4" aria-hidden="true" />
              </button>
              <span className="min-w-[3.75rem] text-center font-mono text-xs tabular-nums text-white/90">
                {currentSlide} / {totalSlides}
              </span>
              <button
                type="button"
                aria-label="下一页"
                aria-disabled={currentSlide >= totalSlides}
                onClick={() => {
                  if (currentSlide < totalSlides) goToSlide(currentSlide + 1);
                  bumpFullscreenHud();
                }}
                className={cn(
                  "flex size-7 items-center justify-center rounded-full transition-colors",
                  currentSlide >= totalSlides
                    ? "cursor-not-allowed opacity-35"
                    : "hover:bg-white/15 active:scale-95",
                )}
              >
                <ChevronRight className="size-4" aria-hidden="true" />
              </button>
              <span className="mx-1 h-3.5 w-px bg-white/20" aria-hidden="true" />
              <button
                type="button"
                onClick={() => void toggleFullscreen()}
                className="flex items-center gap-1.5 rounded-full px-2.5 py-1 text-xs font-medium text-white/90 transition-colors hover:bg-white/15"
              >
                <Minimize2 className="size-3.5" aria-hidden="true" />
                <span>退出放映 (Esc)</span>
              </button>
            </div>
          )}
        </div>
      </div>

      {/* 底部停靠控制栏：绝不遮挡幻灯片内容 */}
      {!isFullscreen && (
        <div className="relative shrink-0 border-t border-border/70 bg-card/95 px-3 py-2 sm:px-4">
          <div
            aria-hidden="true"
            className="absolute top-0 left-0 h-0.5 bg-accent/90 transition-[width] duration-150 ease-out"
            style={{ width: `${progressPct}%` }}
          />
          <div
            ref={toolbarRef}
            role="toolbar"
            aria-label="课件预览控制"
            {...TOOLBAR_FOCUSGROUP_ATTRS}
            className="flex flex-wrap items-center justify-between gap-2"
          >
            {/* 左侧：目录开关 + 单页/连续分段切换 */}
            <div role="group" aria-label="视图切换" className="flex items-center gap-1.5">
              {totalSlides > 1 && (
                <Button
                  type="button"
                  size="icon"
                  variant="ghost"
                  aria-label="切换目录"
                  aria-pressed={showOutline}
                  title="切换目录"
                  onClick={() => setShowOutline((v) => !v)}
                  className={cn(
                    "size-8",
                    showOutline
                      ? "bg-accent-soft text-accent hover:bg-accent-soft"
                      : "text-muted-foreground hover:text-foreground",
                  )}
                >
                  <PanelLeft className="size-4" aria-hidden="true" />
                </Button>
              )}

              <div className="flex items-center rounded-lg border border-border bg-sidebar p-0.5">
                <button
                  type="button"
                  aria-pressed={viewMode === "single"}
                  onClick={() => setViewMode("single")}
                  className={cn(
                    "rounded-md px-2.5 py-1 text-xs font-medium transition-colors duration-150",
                    viewMode === "single"
                      ? "bg-card text-foreground shadow-xs"
                      : "text-muted-foreground hover:text-foreground",
                  )}
                >
                  单页
                </button>
                <button
                  type="button"
                  aria-pressed={viewMode === "scroll"}
                  onClick={() => setViewMode("scroll")}
                  className={cn(
                    "rounded-md px-2.5 py-1 text-xs font-medium transition-colors duration-150",
                    viewMode === "scroll"
                      ? "bg-card text-foreground shadow-xs"
                      : "text-muted-foreground hover:text-foreground",
                  )}
                >
                  连续
                </button>
              </div>
            </div>

            <span role="separator" aria-orientation="vertical" className="hidden h-4 w-px bg-border sm:inline-block" />

            {/* 中部：精确翻页与页码 */}
            <div role="group" aria-label="翻页控制" className="flex items-center gap-1">
              <Button
                type="button"
                size="icon"
                variant="ghost"
                aria-label="上一页"
                title="上一页 (←)"
                aria-disabled={currentSlide <= 1}
                onClick={() => {
                  if (currentSlide > 1) goToSlide(currentSlide - 1);
                }}
                className={cn("size-8", currentSlide <= 1 && "cursor-not-allowed opacity-40")}
              >
                <ChevronLeft className="size-4" aria-hidden="true" />
              </Button>
              <span className="min-w-[4.25rem] text-center font-mono text-xs tabular-nums text-foreground">
                {totalSlides > 0 ? `${currentSlide} / ${totalSlides}` : "— / —"}
              </span>
              <Button
                type="button"
                size="icon"
                variant="ghost"
                aria-label="下一页"
                title="下一页 (→)"
                aria-disabled={currentSlide >= totalSlides}
                onClick={() => {
                  if (currentSlide < totalSlides) goToSlide(currentSlide + 1);
                }}
                className={cn("size-8", currentSlide >= totalSlides && "cursor-not-allowed opacity-40")}
              >
                <ChevronRight className="size-4" aria-hidden="true" />
              </Button>
            </div>

            <span role="separator" aria-orientation="vertical" className="hidden h-4 w-px bg-border sm:inline-block" />

            {/* 右侧：缩放控制 + 放映 CTA */}
            <div role="group" aria-label="缩放与放映" className="flex items-center gap-1.5">
              <div className="flex items-center rounded-lg border border-border bg-sidebar p-0.5">
                <button
                  type="button"
                  aria-label="缩小"
                  title="缩小 (-)"
                  aria-disabled={zoom <= ZOOM_MIN}
                  onClick={() => {
                    if (zoom > ZOOM_MIN) zoomOut();
                  }}
                  className={cn(
                    "flex size-7 items-center justify-center rounded-md text-muted-foreground transition-colors hover:text-foreground",
                    zoom <= ZOOM_MIN && "cursor-not-allowed opacity-40",
                  )}
                >
                  <Minus className="size-3.5" aria-hidden="true" />
                </button>
                <button
                  type="button"
                  aria-label="重置缩放为适应屏幕"
                  title="重置缩放 (0)"
                  onClick={zoomReset}
                  className="min-w-[3rem] rounded-md px-1.5 py-1 text-center font-mono text-[11px] tabular-nums text-foreground transition-colors hover:bg-muted"
                >
                  {zoom}%
                </button>
                <button
                  type="button"
                  aria-label="放大"
                  title="放大 (+)"
                  aria-disabled={zoom >= ZOOM_MAX}
                  onClick={() => {
                    if (zoom < ZOOM_MAX) zoomIn();
                  }}
                  className={cn(
                    "flex size-7 items-center justify-center rounded-md text-muted-foreground transition-colors hover:text-foreground",
                    zoom >= ZOOM_MAX && "cursor-not-allowed opacity-40",
                  )}
                >
                  <Plus className="size-3.5" aria-hidden="true" />
                </button>
              </div>

              <Button
                type="button"
                size="sm"
                aria-disabled={status !== "ready" || totalSlides === 0}
                onClick={() => {
                  if (status === "ready" && totalSlides > 0) {
                    void toggleFullscreen();
                  }
                }}
                className={cn(
                  "h-8 gap-1.5 bg-primary px-3 text-xs font-medium text-primary-foreground transition-[transform,background-color] duration-150 hover:bg-primary/90 active:scale-[0.97]",
                  (status !== "ready" || totalSlides === 0) && "cursor-not-allowed opacity-50",
                )}
              >
                <Play className="size-3.5 fill-current" aria-hidden="true" />
                <span>放映</span>
                <kbd className="hidden rounded bg-primary-foreground/15 px-1 py-0.5 font-mono text-[10px] leading-none sm:inline-block">
                  F5
                </kbd>
              </Button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
