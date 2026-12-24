// DiagramBlock.tsx 渲染对话中的 HTML 可视化图解块与图片灯箱，统一通过 workspaceStore 调度居中展开与画布模式。
import { lazy, memo, Suspense, useCallback, useEffect, useMemo, useState } from "react";
import { Download, ExternalLink, Moon, MoreHorizontal, RotateCw, Sun } from "lucide-react";
import type { CustomRendererProps } from "streamdown";

import type { DiagramLightboxProps } from "@/components/chat/DiagramLightbox";
import { HtmlSandboxFrame } from "@/components/chat/HtmlSandboxFrame";
import {
  VisualBlockFrame,
  type VisualBlockMode,
} from "@/components/chat/VisualBlockFrame";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { useTheme } from "@/hooks/useTheme";
import {
  downloadHtmlDiagram,
  extractHtmlDiagramTitle,
  getDiagramBuildStage,
  hasInlineDiagramHeading,
  isStreamingVisualHtml,
  isVisualHtml,
  nextCanvasTheme,
  openHtmlInNewTab,
  type DiagramBuildStage,
  type HtmlCanvasTheme,
} from "@/lib/htmlDiagram";
import { cn } from "@/lib/utils";
import { useWorkspaceStore } from "@/stores/workspaceStore";

const LazyDiagramLightbox = lazy(() => import("@/components/chat/DiagramLightbox"));

const STAGE_LABELS: Record<DiagramBuildStage, string> = {
  0: "正在构思图解结构…",
  1: "正在绘制视觉元素…",
  2: "正在编排交互逻辑…",
};

const STAGE_STEPS = ["结构", "视觉", "交互"] as const;

export function DiagramLightbox(props: DiagramLightboxProps) {
  if (!props.open) return null;
  return (
    <Suspense fallback={null}>
      <LazyDiagramLightbox {...props} />
    </Suspense>
  );
}

/** 静态零属性蓝图插画：隔离 SSE 增量更新，确保 GPU 合成层动画全程丝滑不重置。 */
const DiagramBlueprintArt = memo(function DiagramBlueprintArt() {
  return (
    <div className="relative flex h-[108px] w-[224px] items-center justify-center overflow-hidden rounded-2xl">
      <svg
        viewBox="0 0 224 108"
        fill="none"
        className="size-full"
        aria-hidden="true"
      >
        <defs>
          <radialGradient id="diagram-focal-halo" cx="50%" cy="50%" r="50%">
            <stop offset="0%" stopColor="var(--primary)" stopOpacity="0.22" />
            <stop offset="100%" stopColor="var(--primary)" stopOpacity="0" />
          </radialGradient>
        </defs>

        <circle
          cx="112"
          cy="50"
          r="46"
          fill="url(#diagram-focal-halo)"
          className="diagram-halo-breathe"
        />

        <path
          d="M66 56 C80 56, 76 46, 86 46"
          stroke="var(--input)"
          strokeWidth="1.5"
          strokeDasharray="3 3"
          strokeLinecap="round"
        />
        <path
          d="M138 46 C148 46, 144 58, 158 58"
          stroke="var(--input)"
          strokeWidth="1.5"
          strokeDasharray="3 3"
          strokeLinecap="round"
        />

        <circle
          cx="76"
          cy="51"
          r="3"
          fill="var(--primary)"
          className="diagram-signal-pulse"
        />
        <circle
          cx="148"
          cy="52"
          r="3"
          fill="var(--primary)"
          className="diagram-signal-pulse"
          style={{ animationDelay: "0.9s" }}
        />

        <g className="diagram-node-float" style={{ animationDelay: "-0.9s" }}>
          <rect
            x="16"
            y="38"
            width="50"
            height="36"
            rx="10"
            fill="var(--card)"
            stroke="var(--border)"
            strokeWidth="1.2"
          />
          <rect x="25" y="49" width="20" height="4" rx="2" fill="var(--muted)" />
          <rect x="25" y="58" width="32" height="3.5" rx="1.75" fill="var(--secondary)" />
        </g>

        <g className="diagram-node-float">
          <rect
            x="86"
            y="24"
            width="52"
            height="48"
            rx="12"
            fill="var(--card)"
            stroke="var(--primary)"
            strokeOpacity="0.58"
            strokeWidth="1.4"
          />
          <circle cx="101" cy="39" r="3.5" fill="var(--primary)" fillOpacity="0.88" />
          <rect x="109" y="37" width="18" height="4" rx="2" fill="var(--accent-soft)" />
          <rect x="97" y="50" width="30" height="4" rx="2" fill="var(--muted)" />
          <rect x="97" y="58" width="22" height="3.5" rx="1.75" fill="var(--secondary)" />
        </g>

        <g className="diagram-node-float" style={{ animationDelay: "-1.8s" }}>
          <rect
            x="158"
            y="40"
            width="50"
            height="36"
            rx="10"
            fill="var(--card)"
            stroke="var(--border)"
            strokeWidth="1.2"
          />
          <rect x="167" y="51" width="24" height="4" rx="2" fill="var(--muted)" />
          <rect x="167" y="60" width="18" height="3.5" rx="1.75" fill="var(--secondary)" />
        </g>
      </svg>

      <div
        aria-hidden="true"
        className="diagram-sheen-sweep pointer-events-none absolute inset-y-0 left-0 w-1/2"
        style={{
          background:
            "linear-gradient(90deg, transparent, color-mix(in oklab, var(--card) 68%, transparent), transparent)",
        }}
      />
    </div>
  );
});

/** 编辑风制图等待画布：仅展示阶段进度与蓝图动效，绝不泄露源码片段或行数。 */
function HtmlDiagramLoadingStage({
  stage,
  overlay = false,
  fadingOut = false,
}: {
  stage: DiagramBuildStage;
  overlay?: boolean;
  fadingOut?: boolean;
}) {
  return (
    <div
      role="status"
      aria-live="polite"
      className={cn(
        "relative flex min-h-[240px] w-full flex-col items-center justify-center overflow-hidden bg-card px-5 py-7",
        overlay &&
          "absolute inset-0 z-10 transition-opacity duration-200 ease-[cubic-bezier(0.23,1,0.32,1)]",
        fadingOut && "pointer-events-none opacity-0",
      )}
    >
      <div aria-hidden="true" className="diagram-drafting-grid pointer-events-none absolute inset-0" />

      <div className="relative flex flex-col items-center gap-3.5">
        <DiagramBlueprintArt />

        <div className="text-center">
          <p className="text-[13px] font-medium tracking-[-0.01em] text-foreground">
            {STAGE_LABELS[stage]}
          </p>
          <p className="mt-1 text-[11.5px] text-muted-foreground">
            完成后将直接呈现可交互图解
          </p>
        </div>

        <ol className="m-0 flex list-none items-center gap-3.5 p-0" aria-label="图解生成阶段">
          {STAGE_STEPS.map((label, idx) => {
            const active = idx === stage;
            const completed = idx < stage;
            return (
              <li
                key={label}
                aria-current={active ? "step" : undefined}
                className={cn(
                  "flex items-center gap-1.5 text-[11px] font-medium transition-colors duration-200",
                  active
                    ? "text-foreground"
                    : completed
                      ? "text-muted-foreground"
                      : "text-muted-foreground/60",
                )}
              >
                <span
                  aria-hidden="true"
                  className={cn(
                    "size-1.5 rounded-full transition-colors duration-200",
                    active
                      ? "animate-pulse bg-primary"
                      : completed
                        ? "bg-primary/70"
                        : "bg-border",
                  )}
                />
                <span>{label}</span>
              </li>
            );
          })}
        </ol>
      </div>
    </div>
  );
}

/** 渲染内联 HTML 交互图解块：流式期呈献蓝图等待动画且零源码泄露，闭合后平滑交接至隔离沙箱。 */
export function HtmlDiagramBlock({ code, isIncomplete }: CustomRendererProps) {
  const { isDark } = useTheme();
  const canvasEnabled = useWorkspaceStore((s) => s.canvasEnabled);
  const openHtmlArtifact = useWorkspaceStore((s) => s.openHtmlArtifact);
  const visual = useMemo(() => isVisualHtml(code), [code]);
  const streamingVisual = useMemo(
    () => (isIncomplete ? isStreamingVisualHtml(code) : visual),
    [code, isIncomplete, visual],
  );
  const extractedTitle = useMemo(
    () => (streamingVisual ? extractHtmlDiagramTitle(code) : null),
    [code, streamingVisual],
  );
  const hasVisibleHeading = useMemo(
    () => (visual ? hasInlineDiagramHeading(code) : false),
    [code, visual],
  );
  const [userMode, setUserMode] = useState<VisualBlockMode | null>(null);
  const [canvasTheme, setCanvasTheme] = useState<HtmlCanvasTheme>("auto");
  const [reloadKey, setReloadKey] = useState(0);
  const [overlayPhase, setOverlayPhase] = useState<"streaming" | "fading" | "hidden">(() =>
    isIncomplete ? "streaming" : "hidden",
  );

  const isStreamingDiagram = Boolean(isIncomplete && streamingVisual);
  const buildStage = isStreamingDiagram ? getDiagramBuildStage(code) : 2;
  const mode: VisualBlockMode = isStreamingDiagram
    ? "preview"
    : (userMode ?? (visual ? "preview" : "code"));
  const trimmed = code.trim();
  const canRenderPreview = !isIncomplete && trimmed.length > 0;
  const effectiveDark = canvasTheme === "auto" ? isDark : canvasTheme === "dark";
  const resolvedTitle = extractedTitle ?? "HTML 交互图解";
  // 预览态且图解正文已自带主标题时，顶栏保持克制的“HTML 图解”眉标，避免与下方主标题重复；代码态或流式阶段展示已识别标题。
  const headerTitle = isStreamingDiagram
    ? extractedTitle
    : mode === "preview" && !isIncomplete && hasVisibleHeading
      ? null
      : extractedTitle;

  useEffect(() => {
    if (isIncomplete) {
      setOverlayPhase("streaming");
      return;
    }
    if (overlayPhase !== "fading") return;
    const timer = window.setTimeout(() => setOverlayPhase("hidden"), 220);
    return () => window.clearTimeout(timer);
  }, [isIncomplete, overlayPhase]);

  const handleFrameReady = useCallback(() => {
    setOverlayPhase((prev) => (prev === "streaming" ? "fading" : prev));
  }, []);

  const showLoadingStage =
    Boolean(isIncomplete) || (overlayPhase !== "hidden" && visual && mode === "preview");
  const isOverlayHandoff = !isIncomplete && showLoadingStage;

  const handleDownloadHtml = () => downloadHtmlDiagram(code, extractedTitle, effectiveDark);
  const handleExpand = () =>
    openHtmlArtifact({ title: resolvedTitle, code, initialTheme: canvasTheme });

  const themeToggleLabel = effectiveDark ? "切换为浅色画布" : "切换为深色画布";

  return (
    <VisualBlockFrame
      label={streamingVisual ? "HTML 图解" : "HTML"}
      title={headerTitle}
      ariaLabel="HTML 图解"
      code={code}
      mode={mode}
      onModeChange={setUserMode}
      isIncomplete={isIncomplete}
      streamingBadge={isStreamingDiagram ? "绘制中" : undefined}
      copyLabel="复制 HTML 源码"
      onExpand={handleExpand}
      expandVariant={canvasEnabled ? "canvas" : "centered"}
      expandDisabled={!canRenderPreview}
      menuActions={
        canRenderPreview ? (
          <DropdownMenu>
            <DropdownMenuTrigger asChild>
              <Button
                type="button"
                variant="ghost"
                size="icon-xs"
                aria-label="更多图解操作"
                title="更多操作"
                className="text-muted-foreground hover:text-foreground"
              >
                <MoreHorizontal className="size-3.5" aria-hidden="true" />
              </Button>
            </DropdownMenuTrigger>
            <DropdownMenuContent align="end" sideOffset={6} className="min-w-[152px]">
              {mode === "preview" && (
                <>
                  <DropdownMenuItem onSelect={() => setCanvasTheme((prev) => nextCanvasTheme(prev, isDark))}>
                    {effectiveDark ? (
                      <Sun className="size-3.5 text-muted-foreground" aria-hidden="true" />
                    ) : (
                      <Moon className="size-3.5 text-muted-foreground" aria-hidden="true" />
                    )}
                    <span>{themeToggleLabel}</span>
                  </DropdownMenuItem>
                  <DropdownMenuItem onSelect={() => setReloadKey((n) => n + 1)}>
                    <RotateCw className="size-3.5 text-muted-foreground" aria-hidden="true" />
                    <span>重新运行</span>
                  </DropdownMenuItem>
                  <DropdownMenuSeparator />
                </>
              )}
              <DropdownMenuItem onSelect={() => openHtmlInNewTab(code, effectiveDark)}>
                <ExternalLink className="size-3.5 text-muted-foreground" aria-hidden="true" />
                <span>新标签页打开</span>
              </DropdownMenuItem>
              <DropdownMenuItem onSelect={handleDownloadHtml}>
                <Download className="size-3.5 text-muted-foreground" aria-hidden="true" />
                <span>下载 .html</span>
              </DropdownMenuItem>
            </DropdownMenuContent>
          </DropdownMenu>
        ) : null
      }
    >
      <div className={showLoadingStage ? "relative min-h-[240px]" : undefined}>
        {!isIncomplete && (
          <HtmlSandboxFrame
            code={code}
            title={resolvedTitle}
            strictCsp
            autoHeight
            canvasTheme={canvasTheme}
            reloadKey={reloadKey}
            hideLoader={overlayPhase !== "hidden"}
            onReady={handleFrameReady}
            onSwitchToCode={() => setUserMode("code")}
            onReload={() => setReloadKey((n) => n + 1)}
            onExpand={handleExpand}
          />
        )}
        {showLoadingStage && (
          <HtmlDiagramLoadingStage
            key="diagram-loading-stage"
            stage={buildStage}
            overlay={isOverlayHandoff}
            fadingOut={overlayPhase === "fading"}
          />
        )}
      </div>
    </VisualBlockFrame>
  );
}
