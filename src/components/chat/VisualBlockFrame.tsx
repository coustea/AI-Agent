// VisualBlockFrame.tsx 提供 HTML / Mermaid / SVG 共用的静谧编辑风卡片外壳与源码高亮视图。
import { useEffect, useState, type CSSProperties, type ReactNode } from "react";
import { createCodePlugin } from "@streamdown/code";
import { Code2, Download, Eye, Maximize2, PanelRightOpen } from "lucide-react";
import type { HighlightResult } from "streamdown";

import { CopyButton } from "@/components/chat/CopyButton";
import { Button } from "@/components/ui/button";
import { Separator } from "@/components/ui/separator";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { useTheme } from "@/hooks/useTheme";
import { cn } from "@/lib/utils";

/** 全局共享 Shiki 双主题配置与高亮实例，供 Streamdown 代码块与图解源码视图共用。 */
export const CODE_HIGHLIGHT_THEMES: ["github-light", "github-dark"] = [
  "github-light",
  "github-dark",
];

export const sharedCodePlugin = createCodePlugin({
  themes: CODE_HIGHLIGHT_THEMES,
});

export type VisualBlockMode = "preview" | "code";
type VisualHighlightLanguage = "html" | "mermaid" | "xml";

interface HighlightedCodeViewProps {
  code: string;
  language: VisualHighlightLanguage;
  isIncomplete?: boolean;
  className?: string;
}

/** 复用全局 Shiki 高亮引擎渲染亮/暗双主题源码视图，异步完成前平滑展示等宽纯文本。 */
export function HighlightedCodeView({
  code,
  language,
  isIncomplete = false,
  className,
}: HighlightedCodeViewProps) {
  const { isDark } = useTheme();
  const [result, setResult] = useState<HighlightResult | null>(() =>
    sharedCodePlugin.highlight({
      code,
      language,
      isIncomplete,
      themes: CODE_HIGHLIGHT_THEMES,
    }),
  );

  useEffect(() => {
    let active = true;
    const sync = sharedCodePlugin.highlight(
      { code, language, isIncomplete, themes: CODE_HIGHLIGHT_THEMES },
      (next) => {
        if (active) setResult(next);
      },
    );
    if (sync) setResult(sync);
    return () => {
      active = false;
    };
  }, [code, language, isIncomplete]);

  const baseClass = cn(
    "m-0 max-h-[28rem] overflow-auto bg-card p-4 font-mono text-[12.5px] leading-[1.68] thin-scrollbar",
    result ? "text-foreground" : "text-foreground/90",
    className,
  );

  if (!result) {
    return (
      <pre className={baseClass}>
        <code>{code}</code>
      </pre>
    );
  }

  return (
    <pre className={baseClass}>
      <code>
        {result.tokens.map((line, lineIdx) => (
          <span key={lineIdx} className="block">
            {line.length === 0
              ? "\n"
              : line.map((token, tokenIdx) => {
                  const style: CSSProperties = {};
                  const color = isDark
                    ? (token.htmlStyle?.["--shiki-dark"] ?? token.color)
                    : (token.htmlStyle?.color ?? token.color);
                  if (color) style.color = color;
                  if (token.htmlStyle?.["font-style"]) style.fontStyle = token.htmlStyle["font-style"];
                  if (token.htmlStyle?.["font-weight"]) style.fontWeight = token.htmlStyle["font-weight"];
                  return (
                    <span key={tokenIdx} style={style}>
                      {token.content}
                    </span>
                  );
                })}
          </span>
        ))}
      </code>
    </pre>
  );
}

interface VisualBlockFrameProps {
  label: string;
  /** 从图解源码提取的语义标题（展示在顶栏主位）。 */
  title?: string | null;
  ariaLabel: string;
  code: string;
  highlightLanguage: VisualHighlightLanguage;
  mode: VisualBlockMode;
  onModeChange: (mode: VisualBlockMode) => void;
  isIncomplete?: boolean;
  statusText?: string;
  previewDisabled?: boolean;
  copyLabel: string;
  onDownload?: () => void;
  downloadLabel?: string;
  downloadTitle?: string;
  downloadDisabled?: boolean;
  extraActions?: ReactNode;
  /** 主展开动作：默认居中展开；仅当用户主动开启画布模式时展示「画布」展开形态。 */
  onExpand?: () => void;
  expandVariant?: "centered" | "canvas";
  expandDisabled?: boolean;
  bodyClassName?: string;
  children: ReactNode;
}

/** 统一可视化卡片外壳：轻顶栏、语义标题、按需浮现次级工具与「展开 / 画布」入口。 */
export function VisualBlockFrame({
  label,
  title,
  ariaLabel,
  code,
  highlightLanguage,
  mode,
  onModeChange,
  isIncomplete = false,
  statusText,
  previewDisabled = false,
  copyLabel,
  onDownload,
  downloadLabel = "下载文件",
  downloadTitle = "下载",
  downloadDisabled = false,
  extraActions,
  onExpand,
  expandVariant = "centered",
  expandDisabled = false,
  bodyClassName,
  children,
}: VisualBlockFrameProps) {
  const isCanvasExpand = expandVariant === "canvas";

  return (
    <figure
      aria-label={ariaLabel}
      className="group/visual not-prose my-5 overflow-hidden rounded-2xl bg-card shadow-card ring-1 ring-foreground/[0.055] transition-shadow duration-200 hover:ring-foreground/[0.09] dark:ring-white/[0.07] dark:hover:ring-white/[0.11]"
    >
      <div className="flex min-h-10 flex-wrap items-center justify-between gap-x-2.5 gap-y-1.5 border-b border-foreground/[0.045] bg-card px-3.5 py-2 dark:border-white/[0.05]">
        <div className="flex min-w-0 items-center gap-2">
          <span
            className={cn(
              "size-1.5 shrink-0 rounded-full",
              isIncomplete ? "animate-pulse bg-primary" : "bg-primary/75",
            )}
            aria-hidden="true"
          />
          {title ? (
            <>
              <span className="truncate font-serif text-[13.5px] font-medium tracking-[-0.01em] text-foreground">
                {title}
              </span>
              <span className="hidden shrink-0 rounded-md bg-secondary/80 px-1.5 py-0.5 text-[10.5px] font-medium text-muted-foreground sm:inline">
                {label}
              </span>
            </>
          ) : (
            <span className="truncate text-[12.5px] font-medium text-foreground/90">{label}</span>
          )}
          {statusText && (
            <span className="truncate text-[11.5px] text-muted-foreground">{statusText}</span>
          )}
        </div>

        <div className="flex max-w-full flex-wrap items-center gap-0.5 sm:gap-1">
          <div className="flex items-center gap-0.5 transition-opacity duration-150 sm:opacity-0 sm:group-hover/visual:opacity-100 sm:group-focus-within/visual:opacity-100">
            {extraActions}
            <CopyButton text={code} label={copyLabel} iconOnly />
            {onDownload && (
              <Button
                type="button"
                variant="ghost"
                size="icon-xs"
                disabled={downloadDisabled}
                onClick={onDownload}
                aria-label={downloadLabel}
                title={downloadTitle}
                className="text-muted-foreground hover:text-foreground"
              >
                <Download className="size-3.5" aria-hidden="true" />
              </Button>
            )}
          </div>

          <Separator orientation="vertical" className="mx-0.5 hidden h-3.5 sm:inline-block" />

          <Tabs value={mode} onValueChange={(v) => onModeChange(v as VisualBlockMode)}>
            <TabsList aria-label="切换预览与代码" className="h-7 rounded-lg bg-secondary/80 p-[2px]">
              <TabsTrigger
                value="preview"
                disabled={previewDisabled}
                className="h-6 gap-1 rounded-md px-2 text-[11.5px]"
              >
                <Eye className="size-3" aria-hidden="true" />
                <span>预览</span>
              </TabsTrigger>
              <TabsTrigger value="code" className="h-6 gap-1 rounded-md px-2 text-[11.5px]">
                <Code2 className="size-3" aria-hidden="true" />
                <span>代码</span>
              </TabsTrigger>
            </TabsList>
          </Tabs>

          {onExpand && (
            <Button
              type="button"
              variant="ghost"
              size="xs"
              disabled={expandDisabled}
              onClick={onExpand}
              aria-label={isCanvasExpand ? "在画布中展开" : "居中展开查看"}
              title={isCanvasExpand ? "在画布中展开" : "居中展开查看"}
              className="h-7 gap-1 rounded-lg px-2 text-[11.5px] text-muted-foreground hover:bg-accent-soft hover:text-accent"
            >
              {isCanvasExpand ? (
                <PanelRightOpen className="size-3.5" aria-hidden="true" />
              ) : (
                <Maximize2 className="size-3.5" aria-hidden="true" />
              )}
              <span className="hidden sm:inline">{isCanvasExpand ? "画布" : "展开"}</span>
            </Button>
          )}
        </div>
      </div>

      {mode === "code" ? (
        <HighlightedCodeView code={code} language={highlightLanguage} isIncomplete={isIncomplete} />
      ) : (
        <div className={cn("bg-card", bodyClassName)}>{children}</div>
      )}
    </figure>
  );
}
