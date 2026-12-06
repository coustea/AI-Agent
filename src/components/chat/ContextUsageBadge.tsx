import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { formatInteger } from "@/lib/files";
import { cn } from "@/lib/utils";
import type { ContextBreakdown } from "@/types/api";

interface ContextUsageBadgeProps {
  tokens: number;
  windowSize: number;
  breakdown?: ContextBreakdown | null;
}

const RING_RADIUS = 5.5;
const RING_CIRCUMFERENCE = 2 * Math.PI * RING_RADIUS;
const TOOL_CLEAR_RATIO = 0.72;
const SUMMARY_TRIGGER_RATIO = 0.85;

const BREAKDOWN_META: Array<{
  key: keyof ContextBreakdown;
  label: string;
  barClass: string;
  hideWhenZero?: boolean;
}> = [
  { key: "system", label: "系统指令", barClass: "bg-accent" },
  { key: "tools", label: "工具定义", barClass: "bg-accent/70" },
  { key: "summary", label: "历史摘要", barClass: "bg-foreground/65", hideWhenZero: true },
  { key: "user", label: "用户消息", barClass: "bg-foreground/45" },
  { key: "assistant", label: "助手消息", barClass: "bg-foreground/30" },
  { key: "tool_results", label: "工具返回", barClass: "bg-foreground/18" },
];

function formatTokenCount(tokens: number): string {
  const safe = Math.max(0, Math.round(tokens));
  if (safe < 1000) return String(safe);
  if (safe < 100_000) return `${(safe / 1000).toFixed(1).replace(/\.0$/, "")}K`;
  if (safe < 1_000_000) return `${Math.round(safe / 1000)}K`;
  return `${(safe / 1_000_000).toFixed(1).replace(/\.0$/, "")}M`;
}

export function ContextUsageBadge({
  tokens,
  windowSize,
  breakdown,
}: ContextUsageBadgeProps) {
  if (windowSize <= 0) return null;

  const safeTokens = Math.max(0, tokens);
  const ratio = Math.min(1, safeTokens / windowSize);
  const pct = (safeTokens / windowSize) * 100;
  const pctText = pct > 0 && pct < 0.1 ? "<0.1%" : `${pct.toFixed(1).replace(/\.0$/, "")}%`;
  const isDanger = ratio >= SUMMARY_TRIGGER_RATIO;
  const isElevated = ratio >= TOOL_CLEAR_RATIO && !isDanger;

  const rows = breakdown
    ? BREAKDOWN_META.map((item) => ({
        ...item,
        value: Math.max(0, breakdown[item.key] ?? 0),
      })).filter((item) => !item.hideWhenZero || item.value > 0)
    : [];

  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <button
          type="button"
          aria-label={`文本上下文估算 ${formatTokenCount(safeTokens)} / ${formatTokenCount(windowSize)} (${pctText})`}
          title="查看文本上下文估算与构成"
          className={cn(
            "inline-flex h-8 items-center gap-1.5 rounded-lg px-2 font-mono text-[11.5px] tabular-nums transition-colors hover:bg-muted",
            isDanger
              ? "font-medium text-destructive"
              : isElevated
                ? "font-medium text-accent"
                : "text-muted-foreground hover:text-foreground",
          )}
        >
          <svg
            viewBox="0 0 16 16"
            className="size-3.5 shrink-0"
            aria-hidden="true"
          >
            <circle
              cx="8"
              cy="8"
              r={RING_RADIUS}
              fill="none"
              stroke="currentColor"
              strokeWidth="1.75"
              className="opacity-20"
            />
            {ratio > 0 && (
              <circle
                cx="8"
                cy="8"
                r={RING_RADIUS}
                fill="none"
                stroke="currentColor"
                strokeWidth="1.75"
                strokeLinecap="round"
                strokeDasharray={RING_CIRCUMFERENCE}
                strokeDashoffset={RING_CIRCUMFERENCE * (1 - ratio)}
                transform="rotate(-90 8 8)"
              />
            )}
          </svg>
          <span>{formatTokenCount(safeTokens)}</span>
          <span className="hidden text-muted-foreground/70 sm:inline">
            / {formatTokenCount(windowSize)}
          </span>
        </button>
      </DropdownMenuTrigger>

      <DropdownMenuContent align="end" className="w-72 p-3">
        <div className="flex items-baseline justify-between gap-2">
          <span className="text-xs font-medium text-foreground">文本上下文估算</span>
          <span
            className={cn(
              "font-mono text-xs font-medium tabular-nums",
              isDanger ? "text-destructive" : "text-foreground",
            )}
          >
            {pctText}
          </span>
        </div>

        <div className="mt-1 font-mono text-[11px] tabular-nums text-muted-foreground">
          {formatInteger(safeTokens)} / {formatInteger(windowSize)} tokens
        </div>

        <div className="relative mt-2.5 flex h-1.5 w-full overflow-hidden rounded-full bg-muted">
          {rows.length > 0 && safeTokens > 0 ? (
            rows.map((item) => {
              if (item.value <= 0) return null;
              const widthPct = Math.min(100, (item.value / windowSize) * 100);
              return (
                <div
                  key={item.key}
                  style={{ width: `${Math.max(widthPct, 0.5)}%` }}
                  className={cn("h-full shrink-0", item.barClass)}
                />
              );
            })
          ) : (
            <div
              style={{ width: `${ratio * 100}%` }}
              className={cn(
                "h-full rounded-full",
                isDanger ? "bg-destructive" : "bg-foreground",
              )}
            />
          )}
          <span
            aria-hidden="true"
            style={{ left: `${TOOL_CLEAR_RATIO * 100}%` }}
            className="pointer-events-none absolute inset-y-0 w-px bg-background/80"
          />
          <span
            aria-hidden="true"
            style={{ left: `${SUMMARY_TRIGGER_RATIO * 100}%` }}
            className="pointer-events-none absolute inset-y-0 w-px bg-destructive/70"
          />
        </div>

        {rows.length > 0 && safeTokens > 0 ? (
          <div className="mt-3 space-y-1.5">
            {rows.map((item) => {
              const share = safeTokens > 0 ? Math.round((item.value / safeTokens) * 100) : 0;
              return (
                <div
                  key={item.key}
                  className="flex items-center justify-between gap-2 text-[11.5px]"
                >
                  <span className="flex items-center gap-2 text-muted-foreground">
                    <span
                      aria-hidden="true"
                      className={cn("size-2 shrink-0 rounded-full", item.barClass)}
                    />
                    <span>{item.label}</span>
                  </span>
                  <span className="font-mono tabular-nums text-foreground">
                    {formatTokenCount(item.value)}
                    <span className="ml-1.5 inline-block w-8 text-right text-muted-foreground">
                      {share}%
                    </span>
                  </span>
                </div>
              );
            })}
          </div>
        ) : (
          <p className="mt-2.5 text-[11px] leading-relaxed text-muted-foreground">
            发送消息后将实时展示文本上下文估算大小与构成。
          </p>
        )}

        <div className="mt-3 space-y-0.5 border-t border-border/70 pt-2 text-[10.5px] text-muted-foreground">
          <div>工具清理 72% · 滚动压缩 85%</div>
          {rows.length > 0 && safeTokens > 0 && (
            <div>总计优先取模型 usage，构成按内容估算分摊</div>
          )}
        </div>
      </DropdownMenuContent>
    </DropdownMenu>
  );
}
