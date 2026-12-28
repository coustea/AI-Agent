// ContextUsageBadge.tsx 原样展示模型响应的 usage 与目录输入预算，不在前端计算占比或阈值。
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import type { ContextUsageSnapshot } from "@/types/api";

interface ContextUsageBadgeProps {
  usage: ContextUsageSnapshot;
}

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

  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <button
          type="button"
          aria-label={`主会话上下文占用 ${formatTokenCount(safeTokens)} / ${formatTokenCount(usage.input_budget)} tokens`}
          title="查看主会话上下文占用"
          className="relative inline-flex h-8 shrink-0 items-center gap-1.5 rounded-full px-2 font-mono text-[11.5px] tabular-nums text-muted-foreground transition-colors hover:bg-muted hover:text-foreground"
        >
          <span>{formatTokenCount(safeTokens)} / {formatTokenCount(usage.input_budget)}</span>
        </button>
      </DropdownMenuTrigger>

      <DropdownMenuContent
        align="end"
        side="top"
        sideOffset={8}
        className="w-76 rounded-2xl border-border/80 bg-popover p-3.5 shadow-lg"
      >
        <div className="text-[12.5px] font-medium text-foreground">上下文占用</div>
        <div className="mt-2.5 flex items-baseline justify-between font-mono text-[11px] tabular-nums">
          <span className="text-foreground">
            {formatFullNumber(safeTokens)}
            <span className="text-muted-foreground"> / {formatFullNumber(usage.input_budget)} tokens</span>
          </span>
          <span className="text-muted-foreground">输入预算</span>
        </div>
        <div className="mt-1.5 flex items-center justify-between text-[10.5px] text-muted-foreground">
          <span>模型总窗口 {formatFullNumber(usage.context_window)}</span>
          <span>预算与余量由上游模型服务提供</span>
        </div>
        <div className="my-3 h-px bg-border/60" />
        <p className="py-1 text-[11.5px] leading-relaxed text-muted-foreground">
          {safeTokens === 0
            ? "当前为空白会话，发送消息后按模型响应的标准 usage 更新。"
            : "上下文占用来自最近一次模型响应的标准 usage；输入预算来自当前模型目录。"}
        </p>
      </DropdownMenuContent>
    </DropdownMenu>
  );
}
