// 消息生成失败时的错误卡片：使用 shadcn Card、Badge、Collapsible 与 Button 分层展示。
import { useState } from "react";
import { AlertCircle, ChevronDown, Play, RotateCcw } from "lucide-react";

import { CopyButton } from "@/components/chat/CopyButton";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import { cn } from "@/lib/utils";

interface MessageErrorCardProps {
  message: string;
  runId?: string | null;
  showActions: boolean;
  onContinue: () => void;
  onRegenerate: () => void;
}

interface ErrorPresentation {
  title: string;
  tag: string;
  hint: string;
}

function describeMessageError(message: string): ErrorPresentation {
  if (/上下文|context.*(?:budget|window)|\bbudget\b|预算/i.test(message)) {
    return {
      title: "输入超过上下文预算",
      tag: "上下文过长",
      hint: "缩短问题或清理会话历史后再试。",
    };
  }
  if (/\b403\b|PermissionDenied|权限|授权/i.test(message)) {
    return {
      title: "模型调用被拒绝",
      tag: "模型鉴权失败",
      hint: "模型渠道拒绝了本次请求，请稍后重试或联系管理员检查模型渠道配置。",
    };
  }
  if (/\b429\b|RateLimit|rate[\s_-]?limit|限流|too many requests/i.test(message)) {
    return {
      title: "模型正在限流",
      tag: "请求过多",
      hint: "稍等片刻后再继续，或切换到其他可用模型。",
    };
  }
  if (/timeout|超时|timed out/i.test(message)) {
    return {
      title: "模型响应超时",
      tag: "请求超时",
      hint: "可以继续执行保留已有进度，或重新生成这一轮回答。",
    };
  }
  if (/\b(?:502|503|504)\b|连接失败|Connection|network|fetch failed/i.test(message)) {
    return {
      title: "模型服务暂时不可用",
      tag: "连接失败",
      hint: "检查模型渠道或网关状态后重试。",
    };
  }
  return {
    title: "回答生成中断",
    tag: "运行失败",
    hint: "已保留当前会话内容。可以查看错误详情，继续执行或重新生成。",
  };
}

export function MessageErrorCard({
  message,
  runId,
  showActions,
  onContinue,
  onRegenerate,
}: MessageErrorCardProps) {
  const [detailsOpen, setDetailsOpen] = useState(false);
  const presentation = describeMessageError(message);

  return (
    <Card role="alert" className="overflow-hidden ring-destructive/25">
      <div className="flex items-start gap-3 px-4 pt-4 pb-3 sm:px-5">
        <span className="flex size-9 shrink-0 items-center justify-center rounded-xl bg-destructive-subtle text-destructive ring-1 ring-destructive/15">
          <AlertCircle className="size-4.5" aria-hidden="true" />
        </span>
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2">
            <h3 className="text-sm font-semibold tracking-[-0.01em] text-foreground">
              {presentation.title}
            </h3>
            <Badge variant="destructive" className="rounded-full px-2 py-px text-[10px]">
              {presentation.tag}
            </Badge>
          </div>
          <p className="mt-1 max-w-[68ch] text-xs leading-5 text-muted-foreground">
            {presentation.hint}
          </p>
        </div>
      </div>

      <Collapsible
        open={detailsOpen}
        onOpenChange={setDetailsOpen}
        className="border-t border-foreground/[0.05] bg-sidebar/55 px-4 sm:px-5 dark:border-white/[0.05]"
      >
        <CollapsibleTrigger className="flex w-full cursor-pointer items-center justify-between gap-3 py-3 text-xs font-medium text-muted-foreground transition-colors hover:text-foreground">
          <span>查看错误详情</span>
          <ChevronDown
            className={cn("size-3.5 shrink-0 transition-transform", detailsOpen && "rotate-180")}
            aria-hidden="true"
          />
        </CollapsibleTrigger>
        <CollapsibleContent forceMount className="data-[state=closed]:hidden">
          <pre className="thin-scrollbar mb-4 max-h-60 max-w-full overflow-y-auto rounded-xl border border-border/70 bg-background/80 p-3 font-mono text-[11px] leading-5 whitespace-pre-wrap break-words text-muted-foreground [overflow-wrap:anywhere]">
            {message}
          </pre>
        </CollapsibleContent>
      </Collapsible>

      <div className="flex flex-col gap-3 border-t border-foreground/[0.05] bg-sidebar/55 px-4 py-3 sm:flex-row sm:items-center sm:justify-between sm:px-5 dark:border-white/[0.05]">
        <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 text-[11px] text-muted-foreground">
          {runId && (
            <code className="break-all font-mono text-[10px] text-muted-foreground sm:text-[11px]">
              运行编号：{runId}
            </code>
          )}
          <CopyButton
            text={`${message}${runId ? `\n运行编号：${runId}` : ""}`}
            label="复制错误信息"
          />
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
