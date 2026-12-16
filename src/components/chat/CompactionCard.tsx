import { AlertCircle, Check, ChevronDown, Loader2, Square } from "lucide-react";

import { MarkdownContent } from "@/components/chat/MarkdownContent";
import { useNowTicker } from "@/hooks/useNowTicker";
import { formatElapsed, formatInteger } from "@/lib/format";
import { formatAgentLabel } from "@/lib/messageTimeline";
import type { ProgressEventData } from "@/types/api";

/** 展示一次自动压缩的状态、上下文估值和已提交摘要。 */
export function CompactionCard({ progress }: { progress: ProgressEventData }) {
  const running = progress.state === "running";
  const now = useNowTicker(running, 1000);
  const elapsed = running && now !== null && progress.startedAt !== undefined
    ? Math.max(progress.elapsed_ms, now - progress.startedAt)
    : progress.elapsed_ms;
  const label = running ? "正在压缩上下文"
    : progress.state === "completed" ? "上下文已压缩"
    : progress.state === "cancelled" ? "上下文压缩已停止" : "压缩未完成，执行进度已保存";
  const Icon = running ? Loader2 : progress.state === "completed" ? Check
    : progress.state === "cancelled" ? Square : AlertCircle;

  return (
    <div className="rounded-xl border border-border/70 bg-muted/30 px-3.5 py-3 text-sm">
      <div className="flex items-center gap-2" role="status" aria-live="polite">
        <Icon aria-hidden="true" className={`size-4 shrink-0 text-muted-foreground ${running ? "animate-spin motion-reduce:animate-none" : ""}`} />
        <span className="font-medium">
          {progress.agent !== "tutor" && `${formatAgentLabel(progress.agent)} · `}{label}
        </span>
        <span className="ml-auto shrink-0 text-xs tabular-nums text-muted-foreground">{formatElapsed(elapsed)}</span>
      </div>
      {running && (progress.attempt ?? 1) > 1 && (
        <p className="mt-1.5 text-xs text-muted-foreground">
          正在重试 · 第 {progress.attempt}{progress.attempts ? `/${progress.attempts}` : ""} 次尝试
        </p>
      )}
      {progress.before_tokens !== undefined && progress.after_tokens !== undefined && (
        <p className="mt-1.5 font-mono text-xs tabular-nums text-muted-foreground">
          {formatInteger(progress.before_tokens)} → {formatInteger(progress.after_tokens)} tokens（估算）
        </p>
      )}
      {progress.state === "failed" && (
        <p className="mt-1.5 text-xs text-muted-foreground">使用「继续执行」重新尝试压缩。</p>
      )}
      {progress.summary && progress.state === "completed" && (
        <details className="group mt-2.5">
          <summary className="flex w-fit cursor-pointer list-none items-center gap-1 text-xs text-muted-foreground hover:text-foreground [&::-webkit-details-marker]:hidden">
            查看摘要<ChevronDown aria-hidden="true" className="size-3.5 transition-transform group-open:rotate-180" />
          </summary>
          <div className="mt-3 border-t border-border/60 pt-3">
            <MarkdownContent content={progress.summary} />
          </div>
        </details>
      )}
    </div>
  );
}
