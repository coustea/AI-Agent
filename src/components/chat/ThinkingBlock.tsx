// ThinkingBlock.tsx 渲染可折叠深度思考块：流式态采用暖纸面跟底滚底卡，完成态收起展示首句摘要预览。
import { useEffect, useMemo, useRef, useState } from "react";
import { Brain, ChevronRight, Loader2 } from "lucide-react";
import { useStickToBottom } from "use-stick-to-bottom";

import { CopyButton } from "@/components/chat/CopyButton";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import { useNowTicker } from "@/hooks/useNowTicker";
import { formatElapsed, resolveLiveElapsedMs } from "@/lib/format";
import { summarizeThinkingPreview } from "@/lib/messageTimeline";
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

  const preview = useMemo(() => summarizeThinkingPreview(thinking), [thinking]);

  if (!thinking.trim()) return null;

  const liveMs = resolveLiveElapsedMs(
    streaming,
    now,
    startedAt,
    thinkingMs,
  );

  return (
    <Collapsible
      open={open}
      onOpenChange={(next) => {
        manualRef.current = true;
        setOpen(next);
      }}
      className="my-1"
    >
      <CollapsibleTrigger
        className={cn(
          "group/think flex max-w-full cursor-pointer select-none items-center gap-2 rounded-xl px-2.5 py-1.5 text-left text-[12.5px] text-muted-foreground transition-colors duration-150 ease-out",
          streaming
            ? "inline-flex bg-accent-soft/55 text-foreground ring-1 ring-primary/15"
            : open
              ? "inline-flex bg-muted/50 text-foreground hover:bg-muted/70 dark:bg-white/[0.04]"
              : "-mx-2.5 inline-flex bg-transparent hover:bg-foreground/[0.04] hover:text-foreground dark:hover:bg-white/[0.05]",
        )}
      >
        {streaming ? (
          <Loader2 className="size-3.5 shrink-0 animate-spin text-accent" aria-hidden="true" />
        ) : (
          <Brain
            className="size-3.5 shrink-0 text-muted-foreground/85 transition-colors group-hover/think:text-foreground"
            aria-hidden="true"
          />
        )}

        <span className="shrink-0 font-medium text-foreground/85 transition-colors group-hover/think:text-foreground">
          {streaming ? "深度思考中…" : "已深度思考"}
        </span>

        {liveMs !== undefined && liveMs > 0 && (
          <span className="shrink-0 font-mono text-[11px] tabular-nums text-muted-foreground/80">
            {formatElapsed(liveMs)}
          </span>
        )}

        {!streaming && !open && preview && (
          <span className="hidden min-w-0 max-w-[360px] truncate text-[12px] text-muted-foreground/80 sm:inline">
            · {preview}
          </span>
        )}

        <ChevronRight
          className={cn(
            "size-3.5 shrink-0 text-muted-foreground/70 transition-transform duration-150 ease-out group-hover/think:text-foreground",
            open && "rotate-90",
          )}
          aria-hidden="true"
        />
      </CollapsibleTrigger>

      <CollapsibleContent
        forceMount
        className="mt-1.5 data-[state=closed]:hidden"
      >
        <div className="relative overflow-hidden rounded-2xl bg-sidebar/75 ring-1 ring-foreground/[0.05] dark:bg-white/[0.03] dark:ring-white/[0.07]">
          {!streaming && (
            <div className="absolute top-2 right-2 z-10">
              <CopyButton text={thinking} label="复制思考过程" iconOnly />
            </div>
          )}
          <div
            ref={scrollRef}
            className="max-h-72 overflow-y-auto px-3.5 py-2.5 pr-10 text-[12.5px] leading-[1.7] whitespace-pre-wrap break-words text-muted-foreground thin-scrollbar"
          >
            <div ref={contentRef} className="space-y-1.5">
              {thinking}
            </div>
          </div>
          {streaming && (
            <div
              aria-hidden="true"
              className="pointer-events-none absolute inset-x-0 bottom-0 h-8 bg-gradient-to-t from-sidebar/95 to-transparent dark:from-[#262624]/95"
            />
          )}
        </div>
      </CollapsibleContent>
    </Collapsible>
  );
}
