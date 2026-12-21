// HtmlCanvasPanel.tsx 提供可复用的 HTML 交互图解展开工作台，同时支持「居中展开弹窗」与「右侧分屏画布」两种呈现形态。
import { useState } from "react";
import {
  Columns2,
  Download,
  ExternalLink,
  Maximize2,
  Monitor,
  Moon,
  RotateCw,
  Smartphone,
  Sparkles,
  Sun,
  Tablet,
  X,
} from "lucide-react";

import { useTheme } from "@/hooks/useTheme";

import { CopyButton } from "@/components/chat/CopyButton";
import { HtmlSandboxFrame } from "@/components/chat/HtmlSandboxFrame";
import {
  HighlightedCodeView,
  type VisualBlockMode,
} from "@/components/chat/VisualBlockFrame";
import { Button } from "@/components/ui/button";
import {
  ResizableHandle,
  ResizablePanel,
  ResizablePanelGroup,
} from "@/components/ui/resizable";
import { Separator } from "@/components/ui/separator";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import {
  downloadHtmlDiagram,
  nextCanvasTheme,
  openHtmlInNewTab,
  type HtmlCanvasTheme,
} from "@/lib/htmlDiagram";
import { cn } from "@/lib/utils";

type CanvasViewMode = VisualBlockMode | "split";
type ViewportPreset = "fluid" | "tablet" | "mobile";
type CanvasPresentation = "centered" | "sidecar";

const VIEWPORT_PRESETS: Array<{
  value: ViewportPreset;
  label: string;
  width: string;
  icon: typeof Monitor;
}> = [
  { value: "fluid", label: "自适应宽度", width: "100%", icon: Monitor },
  { value: "tablet", label: "平板宽度 (768px)", width: "768px", icon: Tablet },
  { value: "mobile", label: "手机宽度 (390px)", width: "390px", icon: Smartphone },
];

interface HtmlCanvasPanelProps {
  title: string;
  code: string;
  /** 呈现形态：centered 为居中展开弹窗（内容带柔和居中舞台）；sidecar 为右侧分屏画布。 */
  presentation?: CanvasPresentation;
  initialTheme?: HtmlCanvasTheme;
  /** 右侧分屏态下允许一键切换为居中展开。 */
  onExpandCentered?: () => void;
  onClose: () => void;
}

/**
 * 统一的 HTML 交互工作台组件：
 * - 支持「预览 / 分屏 / 代码」视图、视口宽度预设、独立明暗切换、重置与导出；
 * - centered 形态下让预览画布以居中卡片舞台呈现，避免宽屏下内容贴边散开。
 */
export function HtmlCanvasPanel({
  title,
  code,
  presentation = "centered",
  initialTheme = "auto",
  onExpandCentered,
  onClose,
}: HtmlCanvasPanelProps) {
  const { isDark: docDark } = useTheme();
  const [mode, setMode] = useState<CanvasViewMode>("preview");
  const [viewport, setViewport] = useState<ViewportPreset>("fluid");
  const [canvasTheme, setCanvasTheme] = useState<HtmlCanvasTheme>(initialTheme);
  const [reloadKey, setReloadKey] = useState(0);

  const effectiveDark = canvasTheme === "auto" ? docDark : canvasTheme === "dark";
  const themeToggleLabel = effectiveDark ? "切换为浅色预览画布" : "切换为深色预览画布";
  const activeViewport = VIEWPORT_PRESETS.find((p) => p.value === viewport) ?? VIEWPORT_PRESETS[0]!;
  // 居中展开态与弹窗共享同一洁净表面（不重复套盒）；仅在切换平板/手机视口模拟时浮起阴影设备画布。
  const isDevicePreview = viewport !== "fluid";

  const handleDownload = () => downloadHtmlDiagram(code, title, effectiveDark);

  return (
    <section
      aria-label={`${presentation === "sidecar" ? "画布" : "展开预览"}：${title}`}
      className="flex h-full min-h-0 w-full flex-col overflow-hidden bg-card"
    >
      <header className="flex h-12 shrink-0 flex-nowrap items-center justify-between gap-2 border-b border-foreground/[0.05] bg-card px-4 dark:border-white/[0.06]">
        <div className="flex min-w-0 items-center gap-2">
          <span className="flex size-6 shrink-0 items-center justify-center rounded-lg bg-accent-soft text-accent">
            <Sparkles className="size-3.5" aria-hidden="true" />
          </span>
          <h2 className="truncate font-serif text-[14.5px] font-semibold tracking-[-0.01em] text-foreground">
            {title}
          </h2>
          {mode === "preview" && (
            <ToggleGroup
              type="single"
              value={viewport}
              onValueChange={(next) => {
                if (next) setViewport(next as ViewportPreset);
              }}
              aria-label="视口宽度"
              className={cn(
                "ml-1 hidden shrink-0",
                presentation === "centered" ? "md:inline-flex" : "2xl:inline-flex",
              )}
            >
              {VIEWPORT_PRESETS.map((preset) => {
                const Icon = preset.icon;
                return (
                  <ToggleGroupItem
                    key={preset.value}
                    value={preset.value}
                    aria-label={preset.label}
                    title={preset.label}
                    className="size-6 p-0"
                  >
                    <Icon className="size-3.5" aria-hidden="true" />
                  </ToggleGroupItem>
                );
              })}
            </ToggleGroup>
          )}
        </div>

        <div className="flex shrink-0 items-center gap-1">
          <Tabs value={mode} onValueChange={(v) => setMode(v as CanvasViewMode)}>
            <TabsList className="h-7 rounded-lg p-0.5">
              <TabsTrigger value="preview" className="h-6 rounded-md px-2 text-[11.5px]">
                预览
              </TabsTrigger>
              <TabsTrigger value="split" className="hidden h-6 gap-1 rounded-md px-2 text-[11.5px] lg:inline-flex">
                <Columns2 className="size-3" aria-hidden="true" />
                <span>分屏</span>
              </TabsTrigger>
              <TabsTrigger value="code" className="h-6 rounded-md px-2 text-[11.5px]">
                代码
              </TabsTrigger>
            </TabsList>
          </Tabs>

          <Separator orientation="vertical" className="mx-0.5 hidden h-3.5 sm:inline-block" />

          <Button
            type="button"
            size="icon-xs"
            variant="ghost"
            aria-label={themeToggleLabel}
            title={themeToggleLabel}
            onClick={() => setCanvasTheme((prev) => nextCanvasTheme(prev, docDark))}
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
            size="icon-xs"
            variant="ghost"
            aria-label="重新运行 HTML"
            title="重新运行"
            onClick={() => setReloadKey((n) => n + 1)}
            className="text-muted-foreground hover:text-foreground"
          >
            <RotateCw className="size-3.5" aria-hidden="true" />
          </Button>

          <CopyButton text={code} label="复制 HTML 源码" iconOnly />

          <Button
            type="button"
            size="icon-xs"
            variant="ghost"
            aria-label="在新标签页中打开 HTML"
            title="新标签页打开"
            onClick={() => openHtmlInNewTab(code, effectiveDark)}
            className="hidden text-muted-foreground hover:text-foreground sm:inline-flex"
          >
            <ExternalLink className="size-3.5" aria-hidden="true" />
          </Button>

          <Button
            type="button"
            size="icon-xs"
            variant="ghost"
            aria-label="下载 HTML 文件"
            title="下载 .html"
            onClick={handleDownload}
            className="text-muted-foreground hover:text-foreground"
          >
            <Download className="size-3.5" aria-hidden="true" />
          </Button>

          {onExpandCentered && (
            <Button
              type="button"
              size="icon-xs"
              variant="ghost"
              aria-label="居中展开查看"
              title="居中展开查看"
              onClick={onExpandCentered}
              className="text-muted-foreground hover:text-foreground"
            >
              <Maximize2 className="size-3.5" aria-hidden="true" />
            </Button>
          )}

          <Button
            type="button"
            size="icon-xs"
            variant="ghost"
            aria-label="关闭预览"
            title="关闭"
            onClick={onClose}
            className="text-muted-foreground hover:text-foreground"
          >
            <X className="size-4" aria-hidden="true" />
          </Button>
        </div>
      </header>

      <div
        className={cn(
          "min-h-0 flex-1 overflow-hidden",
          mode === "preview" && isDevicePreview ? "bg-sidebar/70" : "bg-card",
        )}
      >
        {mode === "code" ? (
          <HighlightedCodeView
            code={code}
            language="html"
            className="h-full max-h-none p-5"
          />
        ) : mode === "split" ? (
          <ResizablePanelGroup orientation="horizontal" className="size-full">
            <ResizablePanel defaultSize="58%" minSize="32%">
              <div className="h-full min-h-0 overflow-hidden bg-card">
                <HtmlSandboxFrame
                  code={code}
                  title={`${title} 分屏预览`}
                  strictCsp
                  autoHeight={false}
                  canvasTheme={canvasTheme}
                  reloadKey={reloadKey}
                  onReload={() => setReloadKey((n) => n + 1)}
                  onSwitchToCode={() => setMode("code")}
                />
              </div>
            </ResizablePanel>
            <ResizableHandle withHandle />
            <ResizablePanel defaultSize="42%" minSize="25%">
              <HighlightedCodeView
                code={code}
                language="html"
                className="h-full max-h-none p-4"
              />
            </ResizablePanel>
          </ResizablePanelGroup>
        ) : (
          <div
            className={cn(
              "flex h-full w-full justify-center overflow-auto",
              isDevicePreview && "p-5 sm:p-6",
            )}
          >
            <div
              style={{ width: activeViewport.width }}
              className={cn(
                "h-full min-h-0 max-w-full shrink-0 overflow-hidden transition-[width] duration-200",
                // 居中展开自适应模式下不套二次边框，仅以舒展的最大宽自然居中排布。
                presentation === "centered" && !isDevicePreview && "max-w-[940px] px-2 sm:px-4",
                isDevicePreview &&
                  "rounded-2xl bg-card shadow-floating ring-1 ring-foreground/[0.06] dark:ring-white/[0.08]",
              )}
            >
              <HtmlSandboxFrame
                code={code}
                title={`${title} 预览`}
                strictCsp
                autoHeight={false}
                canvasTheme={canvasTheme}
                reloadKey={reloadKey}
                onReload={() => setReloadKey((n) => n + 1)}
                onSwitchToCode={() => setMode("code")}
              />
            </div>
          </div>
        )}
      </div>
    </section>
  );
}
