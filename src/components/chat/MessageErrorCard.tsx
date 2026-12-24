// 消息生成失败时的错误卡片：仅展示清晰可读的中文原因与下一步操作，不裸露底层报错细节。
import { AlertCircle, AlertTriangle, Play, RotateCcw } from "lucide-react";

import { CopyButton } from "@/components/chat/CopyButton";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { describeRunError } from "@/lib/errors";
import { cn } from "@/lib/utils";

interface MessageErrorCardProps {
  message: string;
  errorCode?: string;
  runId?: string | null;
  showActions: boolean;
  onContinue: () => void;
  onRegenerate: () => void;
}

export function MessageErrorCard({
  message,
  errorCode,
  runId,
  showActions,
  onContinue,
  onRegenerate,
}: MessageErrorCardProps) {
  const presentation = describeRunError(errorCode, message);
  const isWarning = presentation.tone === "warning";
  const Icon = isWarning ? AlertTriangle : AlertCircle;
  const copySummary = `${presentation.title}（${presentation.tag}）${runId ? `\n运行编号：${runId}` : ""}`;

  return (
    <Card
      role="alert"
      className={cn(
        "overflow-hidden shadow-card ring-0",
        isWarning
          ? "bg-warning-soft/55 dark:bg-warning-soft/30"
          : "bg-destructive-subtle/40 dark:bg-destructive-subtle/25",
      )}
    >
      <div className="flex items-start gap-3 px-4 pt-4 pb-3.5 sm:px-5">
        <span
          className={cn(
            "flex size-9 shrink-0 items-center justify-center rounded-xl",
            isWarning
              ? "bg-warning-soft text-warning"
              : "bg-destructive-subtle text-destructive",
          )}
        >
          <Icon className="size-4.5" aria-hidden="true" />
        </span>
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2">
            <h3 className="text-sm font-semibold tracking-[-0.01em] text-foreground">
              {presentation.title}
            </h3>
            <Badge
              variant={isWarning ? "outline" : "destructive"}
              className={cn(
                "rounded-full px-2 py-px text-[10px]",
                isWarning && "border-warning/30 bg-warning-soft text-warning",
              )}
            >
              {presentation.tag}
            </Badge>
          </div>
          <p className="mt-1 max-w-[68ch] text-xs leading-5 text-muted-foreground">
            {presentation.description}
          </p>
        </div>
      </div>

      <div className="flex flex-col gap-3 border-t border-foreground/[0.05] bg-background/55 px-4 py-3 sm:flex-row sm:items-center sm:justify-between sm:px-5 dark:border-white/[0.06] dark:bg-white/[0.025]">
        <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 text-[11px] text-muted-foreground">
          {runId && (
            <code className="break-all font-mono text-[10px] text-muted-foreground sm:text-[11px]">
              运行编号：{runId}
            </code>
          )}
          <CopyButton text={copySummary} label="复制错误信息" />
        </div>
        {showActions && (
          <div className="grid w-full grid-cols-2 gap-2 sm:flex sm:w-auto sm:justify-end">
            <Button
              type="button"
              size="sm"
              variant="default"
              onClick={onContinue}
              className="w-full sm:w-auto"
            >
              <Play className="size-3" aria-hidden="true" />
              <span>继续执行</span>
            </Button>
            <Button
              type="button"
              size="sm"
              variant="outline"
              onClick={onRegenerate}
              className="w-full sm:w-auto"
            >
              <RotateCcw className="size-3" aria-hidden="true" />
              <span>重新生成</span>
            </Button>
          </div>
        )}
      </div>
    </Card>
  );
}
