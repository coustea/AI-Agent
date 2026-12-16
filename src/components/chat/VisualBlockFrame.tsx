import { useEffect, useState, type CSSProperties, type ReactNode } from "react";
import { Code2, Download, Eye, Maximize2 } from "lucide-react";
import type { HighlightResult } from "streamdown";

import { CopyButton } from "@/components/chat/CopyButton";
import { useDocumentDarkMode } from "@/hooks/useTheme";
import { CODE_HIGHLIGHT_THEMES, sharedCodePlugin } from "@/lib/codeHighlighter";
import { cn } from "@/lib/utils";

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
  const isDark = useDocumentDarkMode();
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

  if (!result) {
    return (
      <pre
        className={cn(
          "m-0 max-h-[28rem] overflow-auto bg-card p-3.5 font-mono text-[12.5px] leading-[1.65] text-foreground/90 thin-scrollbar",
          className,
        )}
      >
        <code>{code}</code>
      </pre>
    );
  }

  return (
    <pre
      className={cn(
        "m-0 max-h-[28rem] overflow-auto bg-card p-3.5 font-mono text-[12.5px] leading-[1.65] text-foreground thin-scrollbar",
        className,
      )}
    >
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
  /** 左上角显示的类型标签，如 HTML / Mermaid / SVG。 */
  label: string;
  ariaLabel: string;
  code: string;
  /** 传给 Shiki 的高亮语言标识，如 html / mermaid / xml。 */
  highlightLanguage: VisualHighlightLanguage;
  mode: VisualBlockMode;
  onModeChange: (mode: VisualBlockMode) => void;
  isIncomplete?: boolean;
  /** 流式生成时的状态说明，显示在顶栏左侧。 */
  statusText?: string;
  previewDisabled?: boolean;
  copyLabel: string;
  onDownload?: () => void;
  downloadLabel?: string;
  downloadTitle?: string;
  downloadDisabled?: boolean;
  extraActions?: ReactNode;
  onFullscreen?: () => void;
  fullscreenDisabled?: boolean;
  bodyClassName?: string;
  children: ReactNode;
}

/**
 * 所有可预览代码块（HTML / Mermaid / SVG）的统一卡片外壳：
 * 集成式不遮挡顶栏 + 右上角「预览 | 代码」分段切换 + Shiki 语法高亮源码 + 复制/下载/全屏。
 */
export function VisualBlockFrame({
  label,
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
  onFullscreen,
  fullscreenDisabled = false,
  bodyClassName,
  children,
}: VisualBlockFrameProps) {
  return (
    <figure
      aria-label={ariaLabel}
      className="not-prose my-4 overflow-hidden rounded-xl border border-border bg-card shadow-2xs"
    >
      <div className="flex h-9 items-center justify-between gap-2 border-b border-border/80 bg-sidebar/85 px-3">
        <div className="flex min-w-0 items-center gap-2">
          <span className="font-mono text-[11px] font-medium tracking-wide text-muted-foreground">
            {label}
          </span>
          {statusText && (
            <span className="truncate text-[11px] text-muted-foreground/85">{statusText}</span>
          )}
        </div>

        <div className="flex shrink-0 items-center gap-1">
          <div
            role="tablist"
            aria-label="切换预览与代码"
            className="inline-flex h-6.5 items-center rounded-lg border border-border/80 bg-background/80 p-0.5 text-[11.5px]"
          >
            <button
              type="button"
              role="tab"
              aria-selected={mode === "preview"}
              disabled={previewDisabled}
              onClick={() => onModeChange("preview")}
              className={cn(
                "inline-flex h-5.5 items-center gap-1 rounded-md px-2 transition-colors disabled:opacity-40",
                mode === "preview"
                  ? "bg-card font-medium text-foreground shadow-2xs"
                  : "text-muted-foreground hover:text-foreground",
              )}
            >
              <Eye className="size-3" aria-hidden="true" />
              <span>预览</span>
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={mode === "code"}
              onClick={() => onModeChange("code")}
              className={cn(
                "inline-flex h-5.5 items-center gap-1 rounded-md px-2 transition-colors",
                mode === "code"
                  ? "bg-card font-medium text-foreground shadow-2xs"
                  : "text-muted-foreground hover:text-foreground",
              )}
            >
              <Code2 className="size-3" aria-hidden="true" />
              <span>代码</span>
            </button>
          </div>

          <span className="mx-0.5 h-3.5 w-px bg-border/80" aria-hidden="true" />

          <CopyButton text={code} label={copyLabel} iconOnly />

          {onDownload && (
            <button
              type="button"
              disabled={downloadDisabled}
              onClick={onDownload}
              aria-label={downloadLabel}
              title={downloadTitle}
              className="inline-flex size-7 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-muted hover:text-foreground disabled:opacity-40"
            >
              <Download className="size-3.5" aria-hidden="true" />
            </button>
          )}

          {extraActions}

          {onFullscreen && (
            <button
              type="button"
              disabled={fullscreenDisabled}
              onClick={onFullscreen}
              aria-label="全屏查看"
              title="全屏查看"
              className="inline-flex size-7 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-muted hover:text-foreground disabled:opacity-40"
            >
              <Maximize2 className="size-3.5" aria-hidden="true" />
            </button>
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
