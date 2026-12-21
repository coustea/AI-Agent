// ThinkingBlock.tsx 渲染可折叠深度思考块，流式输出阶段基于 use-stick-to-bottom 自动滚底。
import { useEffect, useRef, useState } from "react";
import { Brain, ChevronRight, Loader2 } from "lucide-react";
import { useStickToBottom } from "use-stick-to-bottom";

import { CopyButton } from "@/components/chat/CopyButton";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import { useNowTicker } from "@/hooks/useNowTicker";
import { formatElapsed } from "@/lib/format";
import { cn } from "@/lib/utils";

export function ThinkingBlock({
  thinking,
  thinkingMs,
  startedAt,
  streaming,
}: {
  thinking: string;
  thinkingMs?: number;
  startedAt?: number;
  streaming: boolean;
}) {
  const [open, setOpen] = useState(streaming);
  const now = useNowTicker(streaming && startedAt !== undefined, 200);
  const manualRef = useRef(false);
  const { scrollRef, contentRef } = useStickToBottom({
    initial: "instant",
    resize: "instant",
  });

  useEffect(() => {
    if (manualRef.current) return;
    setOpen(streaming);
  }, [streaming]);

  if (!thinking.trim()) return null;

  const liveMs =
    streaming && now !== null && startedAt !== undefined ? Math.max(0, now - startedAt) : thinkingMs;

  return (
    <Collapsible
      open={open}
      onOpenChange={(next) => {
        manualRef.current = true;
        setOpen(next);
      }}
      className={cn(
        "my-2 overflow-hidden rounded-xl transition-colors",
        streaming
          ? "bg-accent-soft/45 ring-1 ring-primary/25"
          : "bg-card shadow-card ring-1 ring-foreground/[0.05] dark:ring-white/[0.07]",
      )}
    >
      <CollapsibleTrigger className="flex w-full cursor-pointer select-none items-center gap-2 px-3 py-2 text-left text-[13px] text-muted-foreground transition-colors hover:bg-muted/50 hover:text-foreground">
        <span
          className={cn(
            "flex size-5 shrink-0 items-center justify-center rounded-md",
            streaming ? "bg-accent-soft text-accent" : "bg-secondary text-muted-foreground",
          )}
        >
          {streaming ? (
            <Loader2 className="size-3 animate-spin" aria-hidden="true" />
          ) : (
            <Brain className="size-3" aria-hidden="true" />
          )}
        </span>

        <span className="font-medium text-foreground">
          {streaming ? "深度思考中…" : "已深度思考"}
        </span>

        <span className="ml-auto flex shrink-0 items-center gap-1.5">
          {liveMs !== undefined && liveMs > 0 && (
            <span className="font-mono text-[11px] tabular-nums text-muted-foreground">
              {formatElapsed(liveMs)}
            </span>
          )}
          <ChevronRight
            className={cn(
              "size-3.5 shrink-0 text-muted-foreground transition-transform duration-150",
              open && "rotate-90",
            )}
            aria-hidden="true"
          />
        </span>
      </CollapsibleTrigger>

      <CollapsibleContent
        forceMount
        className="relative border-t border-foreground/[0.045] bg-sidebar/55 px-3.5 py-3 data-[state=closed]:hidden dark:border-white/[0.05]"
      >
        {!streaming && (
          <div className="absolute top-2 right-2">
            <CopyButton text={thinking} label="复制思考过程" iconOnly />
          </div>
        )}
        <div
          ref={scrollRef}
          className="max-h-72 overflow-y-auto pr-8 text-[13px] leading-relaxed whitespace-pre-wrap break-words text-muted-foreground thin-scrollbar"
        >
          <div ref={contentRef}>{thinking}</div>
        </div>
      </CollapsibleContent>
    </Collapsible>
  );
}
