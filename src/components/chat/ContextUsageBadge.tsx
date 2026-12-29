// ContextUsageBadge.tsx 展示上下文占用刻度与按消息类型的输入估算占比。
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import type { ContextUsageSnapshot } from "@/types/api";

interface ContextUsageBadgeProps {
  usage: ContextUsageSnapshot;
}

const BREAKDOWN_LABELS: Record<string, string> = {
  system: "系统提示词",
  tools: "工具定义",
  user: "用户消息",
  assistant: "助手消息",
  tool: "工具结果",
};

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

export function ContextUsageBadge({ usage }: ContextUsageBadgeProps) {
  if (usage.input_budget <= 0) return null;

  const safeTokens = Math.max(0, usage.input_tokens);
  const percent = Math.min(100, Math.max(0, (safeTokens / usage.input_budget) * 100));
  const risky = usage.overflow || percent >= 90;
  const breakdownTotal = usage.breakdown.reduce(
    (sum, item) => sum + Math.max(0, item.tokens),
    0,
  );

  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <button
          type="button"
          aria-label={`主会话上下文占用 ${formatTokenCount(safeTokens)} / ${formatTokenCount(usage.input_budget)} tokens`}
          title="查看主会话上下文占用"
          className={`relative inline-flex h-8 shrink-0 items-center gap-1.5 rounded-full px-2 font-mono text-[11.5px] tabular-nums transition-colors hover:bg-muted ${
            risky ? "text-destructive" : "text-muted-foreground hover:text-foreground"
          }`}
        >
          <span>{formatTokenCount(safeTokens)} / {formatTokenCount(usage.input_budget)}</span>
        </button>
      </DropdownMenuTrigger>

      <DropdownMenuContent
        align="end"
        side="top"
        sideOffset={8}
        className="w-80 rounded-2xl border-border/80 bg-popover p-3.5 shadow-lg"
      >
        <div className="flex items-center justify-between">
          <span className="text-[12.5px] font-medium text-foreground">上下文占用</span>
          <span className="font-mono text-[11px] tabular-nums text-muted-foreground">
            {percent.toFixed(1)}%
          </span>
        </div>
        <div className="mt-2.5 flex items-baseline justify-between font-mono text-[11px] tabular-nums">
          <span className="text-foreground">
            {formatFullNumber(safeTokens)}
            <span className="text-muted-foreground"> / {formatFullNumber(usage.input_budget)} tokens</span>
          </span>
          <span className="text-muted-foreground">输入预算</span>
        </div>
        <div className="mt-2 h-1.5 w-full overflow-hidden rounded-full bg-muted">
          <div
            className={`h-full rounded-full transition-all ${risky ? "bg-destructive" : "bg-primary"}`}
            style={{ width: `${percent}%` }}
          />
        </div>
        <div className="mt-1.5 flex items-center justify-between text-[10.5px] text-muted-foreground">
          <span>模型总窗口 {formatFullNumber(usage.context_window)}</span>
          <span>{usage.estimated ? "发送前估算" : "最近一次响应 usage"}</span>
        </div>
        {usage.overflow && (
          <p className="mt-2 text-[11px] text-destructive">
            已超出当前模型的上下文容量，请新建对话、移除部分附件或切换更大上下文模型。
          </p>
        )}

        {usage.breakdown.length > 0 && (
          <>
            <div className="my-3 h-px bg-border/60" />
            <div className="flex items-center justify-between text-[11px] text-muted-foreground">
              <span>输入构成（运行开始时估算）</span>
              <span className="font-mono tabular-nums">{formatTokenCount(breakdownTotal)}</span>
            </div>
            <ul className="mt-2 space-y-2">
              {usage.breakdown.map((item) => {
                const share = breakdownTotal > 0 ? (item.tokens / breakdownTotal) * 100 : 0;
                return (
                  <li key={item.type}>
                    <div className="flex items-center justify-between text-[11px]">
                      <span className="text-foreground/85">
                        {BREAKDOWN_LABELS[item.type] ?? item.type}
                      </span>
                      <span className="font-mono tabular-nums text-muted-foreground">
                        {formatTokenCount(item.tokens)} · {share.toFixed(1)}%
                      </span>
                    </div>
                    <div className="mt-1 h-1 w-full overflow-hidden rounded-full bg-muted">
                      <div
                        className="h-full rounded-full bg-primary/70"
                        style={{ width: `${share}%` }}
                      />
                    </div>
                  </li>
                );
              })}
            </ul>
          </>
        )}

        {usage.output_tokens > 0 && (
          <p className="mt-3 text-[10.5px] text-muted-foreground">
            最近一次响应输出 {formatFullNumber(usage.output_tokens)} tokens
          </p>
        )}
        <p className="mt-2 text-[11px] leading-relaxed text-muted-foreground">
          {usage.estimated
            ? "当前占用为发送前的输入估算；收到模型响应后按上游返回的标准 usage 更新。"
            : "占用来自最近一次模型响应的标准 usage；输入构成来自运行开始时的一次性估算。"}
        </p>
      </DropdownMenuContent>
    </DropdownMenu>
  );
}
