// ContextUsageBadge.tsx 渲染输入框右侧主 Agent 上下文环形占比与点击展开构成明细浮层。
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { cn } from "@/lib/utils";
import type { ContextBreakdown, ContextUsageSnapshot } from "@/types/api";

interface ContextUsageBadgeProps {
  usage: ContextUsageSnapshot;
}

const RING_RADIUS = 5.5;
const RING_CIRCUMFERENCE = 2 * Math.PI * RING_RADIUS;
const DEFAULT_CLEAR_RATIO = 0.72;
const DEFAULT_SUMMARIZE_RATIO = 0.85;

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

export function formatTokenCount(tokens: number): string {
  const safe = Math.max(0, Math.round(tokens));
  if (safe < 1000) return String(safe);
  if (safe < 100_000) return `${(safe / 1000).toFixed(1).replace(/\.0$/, "")}K`;
  if (safe < 1_000_000) return `${Math.round(safe / 1000)}K`;
  return `${(safe / 1_000_000).toFixed(1).replace(/\.0$/, "")}M`;
}

function formatFullNumber(value: number): string {
  return Math.max(0, Math.round(value)).toLocaleString("en-US");
}

export function resolveContextTone(usage: ContextUsageSnapshot): "normal" | "warn" | "danger" {
  if (usage.input_budget <= 0) return "normal";
  const ratio = usage.input_tokens / usage.input_budget;
  const clearRatio = usage.clear_tools_ratio ?? DEFAULT_CLEAR_RATIO;
  const summarizeRatio = usage.summarize_ratio ?? DEFAULT_SUMMARIZE_RATIO;
  if (usage.exceeds || (summarizeRatio > 0 && ratio >= summarizeRatio)) return "danger";
  if (clearRatio > 0 && ratio >= clearRatio) return "warn";
  return "normal";
}

export function ContextUsageBadge({ usage }: ContextUsageBadgeProps) {
  if (usage.input_budget <= 0) return null;

  const safeTokens = Math.max(0, usage.input_tokens);
  const ratio = Math.min(1, safeTokens / usage.input_budget);
  const pct = (safeTokens / usage.input_budget) * 100;
  const pctText =
    safeTokens === 0
      ? "0%"
      : pct < 0.1
        ? "<0.1%"
        : `${pct.toFixed(1).replace(/\.0$/, "")}%`;

  const clearRatio = usage.clear_tools_ratio ?? DEFAULT_CLEAR_RATIO;
  const summarizeRatio = usage.summarize_ratio ?? DEFAULT_SUMMARIZE_RATIO;
  const tone = resolveContextTone(usage);
  const strokeDashoffset = RING_CIRCUMFERENCE * (1 - ratio);

  const rows = usage.breakdown
    ? BREAKDOWN_META.map((item) => ({
        ...item,
        value: Math.max(0, usage.breakdown?.[item.key] ?? 0),
      })).filter((item) => !item.hideWhenZero || item.value > 0)
    : [];

  const breakdownSum = rows.reduce((acc, row) => acc + row.value, 0);

  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <button
          type="button"
          aria-label={`主会话上下文占用 ${formatTokenCount(safeTokens)} / ${formatTokenCount(usage.input_budget)} (${pctText})`}
          title="查看主会话上下文占用与构成"
          className={cn(
            "relative inline-flex h-8 shrink-0 items-center gap-1.5 rounded-full px-2 font-mono text-[11.5px] tabular-nums transition-colors hover:bg-muted",
            tone === "danger"
              ? "font-medium text-destructive"
              : tone === "warn"
                ? "font-medium text-amber-600 dark:text-amber-400"
                : "text-muted-foreground hover:text-foreground",
          )}
        >
          <svg
            width="14"
            height="14"
            viewBox="0 0 14 14"
            className="shrink-0 -rotate-90"
            aria-hidden="true"
          >
            <circle
              cx="7"
              cy="7"
              r={RING_RADIUS}
              fill="none"
              stroke="currentColor"
              strokeWidth="1.6"
              className="opacity-20"
            />
            <circle
              cx="7"
              cy="7"
              r={RING_RADIUS}
              fill="none"
              stroke="currentColor"
              strokeWidth="1.6"
              strokeLinecap="round"
              strokeDasharray={RING_CIRCUMFERENCE}
              strokeDashoffset={strokeDashoffset}
              className="transition-[stroke-dashoffset] duration-300 ease-out"
            />
          </svg>
          <span>{pctText}</span>
          {usage.compacted && (
            <span
              className="size-1.5 rounded-full bg-accent"
              aria-label="已自动压缩历史"
            />
          )}
        </button>
      </DropdownMenuTrigger>

      <DropdownMenuContent
        align="end"
        side="top"
        sideOffset={8}
        className="w-76 rounded-2xl border-border/80 bg-popover p-3.5 shadow-lg"
      >
        <div className="flex items-center justify-between gap-2">
          <div className="flex items-center gap-1.5">
            <span className="text-[12.5px] font-medium text-foreground">上下文占用</span>
            {usage.compacted && (
              <span className="rounded-full bg-accent-soft px-1.5 py-0.5 text-[10px] font-medium text-accent">
                已压缩
              </span>
            )}
          </div>
          <span
            className={cn(
              "font-mono text-[12.5px] font-semibold tabular-nums",
              tone === "danger"
                ? "text-destructive"
                : tone === "warn"
                  ? "text-amber-600 dark:text-amber-400"
                  : "text-foreground",
            )}
          >
            {pctText}
          </span>
        </div>

        <div className="mt-2.5 flex items-baseline justify-between font-mono text-[11px] tabular-nums">
          <span className="text-foreground">
            {formatFullNumber(safeTokens)}
            <span className="text-muted-foreground"> / {formatFullNumber(usage.input_budget)} tokens</span>
          </span>
          <span className="text-muted-foreground">可用输入</span>
        </div>

        {/* 主进度条 + 后端动态清理/摘要阈值刻度线 */}
        <div className="relative mt-1.5 h-2 w-full overflow-hidden rounded-full bg-foreground/[0.08] dark:bg-white/[0.1]">
          <div
            className={cn(
              "h-full rounded-full transition-[width] duration-300 ease-out",
              tone === "danger"
                ? "bg-destructive"
                : tone === "warn"
                  ? "bg-amber-500"
                  : "bg-accent",
            )}
            style={{ width: `${Math.max(safeTokens > 0 ? 1.5 : 0, ratio * 100)}%` }}
          />
          {clearRatio > 0 && clearRatio < 1 && (
            <span
              className="pointer-events-none absolute top-0 h-full w-px bg-amber-600/60 dark:bg-amber-400/60"
              style={{ left: `${clearRatio * 100}%` }}
              title={`工具清理阈值 ${Math.round(clearRatio * 100)}%`}
            />
          )}
          {summarizeRatio > 0 && summarizeRatio < 1 && (
            <span
              className="pointer-events-none absolute top-0 h-full w-px bg-destructive/70"
              style={{ left: `${summarizeRatio * 100}%` }}
              title={`历史摘要阈值 ${Math.round(summarizeRatio * 100)}%`}
            />
          )}
        </div>

        <div className="mt-1.5 flex items-center justify-between text-[10.5px] text-muted-foreground">
          <span>模型总窗口 {formatFullNumber(usage.context_window)}</span>
          <span>已扣输出预留与余量</span>
        </div>

        <div className="my-3 h-px bg-border/60" />

        {safeTokens === 0 ? (
          <p className="py-1 text-[11.5px] leading-relaxed text-muted-foreground">
            当前为空白会话，尚未产生上下文占用。发送消息后将按 ModelGate 估算结果实时更新。
          </p>
        ) : rows.length > 0 ? (
          <div className="space-y-2">
            {rows.map((row) => {
              const barPct = breakdownSum > 0 ? (row.value / breakdownSum) * 100 : 0;
              return (
                <div key={row.key} className="space-y-1">
                  <div className="flex items-center justify-between text-[11px]">
                    <span className="text-muted-foreground">{row.label}</span>
                    <span className="font-mono tabular-nums text-foreground">
                      {formatFullNumber(row.value)}
                      <span className="ml-1.5 text-muted-foreground">
                        {barPct > 0 && barPct < 1 ? "<1%" : `${Math.round(barPct)}%`}
                      </span>
                    </span>
                  </div>
                  <div className="h-1 w-full overflow-hidden rounded-full bg-foreground/[0.06] dark:bg-white/[0.08]">
                    <div
                      className={cn("h-full rounded-full transition-[width] duration-300", row.barClass)}
                      style={{ width: `${Math.max(row.value > 0 ? 1 : 0, barPct)}%` }}
                    />
                  </div>
                </div>
              );
            })}
          </div>
        ) : (
          <p className="py-1 text-[11.5px] text-muted-foreground">
            当前快照仅包含总占用数。
          </p>
        )}

        <div className="mt-3 rounded-lg bg-foreground/[0.03] px-2.5 py-2 text-[10.5px] leading-relaxed text-muted-foreground dark:bg-white/[0.04]">
          {tone === "danger"
            ? `已达压缩阈值（${Math.round(summarizeRatio * 100)}%），下次主模型调用前将自动压缩较早历史。`
            : tone === "warn"
              ? `已达清理阈值（${Math.round(clearRatio * 100)}%），后续将自动清理早先工具输出。`
              : `上下文充足 · 清理线 ${Math.round(clearRatio * 100)}% · 摘要线 ${Math.round(summarizeRatio * 100)}%（仅计主 Agent）`}
        </div>
      </DropdownMenuContent>
    </DropdownMenu>
  );
}
