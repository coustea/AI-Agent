// VisualBlockFrame.tsx 提供 HTML 图解的静谧编辑风单行卡片外壳与源码高亮视图。
import { useEffect, useState, type CSSProperties, type ReactNode } from "react";
import { createCodePlugin } from "@streamdown/code";
import { Code2, Eye, Maximize2, PanelRightOpen } from "lucide-react";
import type { HighlightResult } from "streamdown";

import { CopyButton } from "@/components/chat/CopyButton";
import { Button } from "@/components/ui/button";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { useTheme } from "@/hooks/useTheme";
import { cn } from "@/lib/utils";

/** 全局共享 Shiki 双主题配置与高亮实例，供 Streamdown 代码块与图解源码视图共用。 */
const CODE_HIGHLIGHT_THEMES: ["github-light", "github-dark"] = [
  "github-light",
  "github-dark",
];

export const sharedCodePlugin = createCodePlugin({
  themes: CODE_HIGHLIGHT_THEMES,
});

export type VisualBlockMode = "preview" | "code";

interface HighlightedCodeViewProps {
  code: string;
  isIncomplete?: boolean;
  className?: string;
}

/** 复用全局 Shiki 高亮引擎渲染亮/暗双主题源码视图，异步完成前平滑展示等宽纯文本。 */
export function HighlightedCodeView({
  code,
  isIncomplete = false,
  className,
}: HighlightedCodeViewProps) {
  const { isDark } = useTheme();
  const [result, setResult] = useState<HighlightResult | null>(() =>
    sharedCodePlugin.highlight({
      code,
      language: "html",
      isIncomplete,
      themes: CODE_HIGHLIGHT_THEMES,
    }),
  );

  useEffect(() => {
    let active = true;
    const sync = sharedCodePlugin.highlight(
      { code, language: "html", isIncomplete, themes: CODE_HIGHLIGHT_THEMES },
      (next) => {
        if (active) setResult(next);
      },
    );
    if (sync) setResult(sync);
    return () => {
      active = false;
    };
  }, [code, isIncomplete]);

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
  /** 顶栏展示标题；未传入时仅展示克制的 label，避免与图解内嵌主标题重复。 */
  title?: string | null;
  ariaLabel: string;
  code: string;
  mode: VisualBlockMode;
  onModeChange: (mode: VisualBlockMode) => void;
  isIncomplete?: boolean;
  /** 传入后在顶栏右侧仅展示状态标签，隐藏预览/代码与次级操作按钮。 */
  streamingBadge?: string;
  copyLabel: string;
  /** 右侧末尾收纳的更多操作菜单（如明暗画布、重载、新标签页、下载）。 */
  menuActions?: ReactNode;
  /** 主展开动作：默认居中展开；仅当用户主动开启画布模式时展示「画布」展开形态。 */
  onExpand?: () => void;
  expandVariant?: "centered" | "canvas";
  expandDisabled?: boolean;
  children: ReactNode;
}

/** 统一可视化卡片外壳：严格单行顶栏、零隐形占位、去重标题与「预览/代码 + 展开 + 更多」清晰布局。 */
export function VisualBlockFrame({
  label,
  title,
  ariaLabel,
  code,
  mode,
  onModeChange,
  isIncomplete = false,
  streamingBadge,
  copyLabel,
  menuActions,
  onExpand,
  expandVariant = "centered",
  expandDisabled = false,
  children,
}: VisualBlockFrameProps) {
  const isCanvasExpand = expandVariant === "canvas";

  return (
    <figure
      aria-label={ariaLabel}
      className="group/visual not-prose my-5 overflow-hidden rounded-2xl bg-card shadow-card transition-shadow duration-200 dark:ring-1 dark:ring-white/[0.07]"
    >
      <div className="flex h-11 flex-nowrap items-center justify-between gap-3 border-b border-foreground/[0.045] bg-card px-4 dark:border-white/[0.05]">
        <div className="flex min-w-0 flex-1 items-center gap-2">
          <span
            className={cn(
              "size-1.5 shrink-0 rounded-full",
              isIncomplete ? "animate-pulse bg-primary" : "bg-primary/75",
            )}
            aria-hidden="true"
          />
          {title ? (
            <span className="truncate text-[13px] font-medium tracking-[-0.01em] text-foreground">
              {title}
            </span>
          ) : (
            <span className="truncate text-[12px] font-medium text-muted-foreground">{label}</span>
          )}
        </div>

        <div className="flex shrink-0 items-center gap-1">
          {streamingBadge ? (
            <span className="inline-flex h-6 items-center rounded-full bg-accent-soft px-2.5 text-[11px] font-medium text-accent">
              {streamingBadge}
            </span>
          ) : (
            <>
              <Tabs value={mode} onValueChange={(v) => onModeChange(v as VisualBlockMode)}>
                <TabsList aria-label="切换预览与代码" className="h-7 rounded-lg bg-secondary/80 p-[2px]">
                  <TabsTrigger value="preview" className="h-6 gap-1 rounded-md px-2 text-[11.5px]">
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

              <CopyButton text={code} label={copyLabel} iconOnly />

              {menuActions}
            </>
          )}
        </div>
      </div>

      {mode === "code" ? (
        <HighlightedCodeView code={code} isIncomplete={isIncomplete} />
      ) : (
        <div className="bg-card">{children}</div>
      )}
    </figure>
  );
}
