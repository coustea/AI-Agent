import { useEffect, useRef, useState } from "react";
import { Brain, ChevronRight, Loader2 } from "lucide-react";

import { CopyButton } from "@/components/chat/CopyButton";
import { formatElapsed } from "@/lib/files";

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
  const [now, setNow] = useState<number | null>(null);
  const manualRef = useRef(false);
  const scrollRef = useRef<HTMLDivElement>(null);
  const stickRef = useRef(true);

  useEffect(() => {
    if (manualRef.current) return;
    setOpen(streaming);
  }, [streaming]);

  useEffect(() => {
    if (!streaming || startedAt === undefined) {
      setNow(null);
      return;
    }
    setNow(Date.now());
    const id = window.setInterval(() => setNow(Date.now()), 200);
    return () => window.clearInterval(id);
  }, [streaming, startedAt]);

  useEffect(() => {
    const el = scrollRef.current;
    if (!streaming || !open || !el || !stickRef.current) return;
    el.scrollTop = el.scrollHeight;
  }, [thinking, streaming, open]);

  if (!thinking.trim()) return null;

  const liveMs =
    streaming && now !== null && startedAt !== undefined ? Math.max(0, now - startedAt) : thinkingMs;

  return (
    <details className="disclosure my-1.5" open={open}>
      <summary
        onClick={(e) => {
          e.preventDefault();
          manualRef.current = true;
          setOpen((v) => !v);
        }}
        className="group/think inline-flex max-w-full select-none items-center gap-1.5 rounded-lg py-1 text-left text-[13px] text-muted-foreground transition-colors hover:text-foreground"
      >
        {streaming ? (
          <>
            <Loader2 className="size-3.5 shrink-0 animate-spin text-foreground" aria-hidden="true" />
            <span className="font-medium text-foreground">深度思考中…</span>
          </>
        ) : (
          <>
            <Brain className="size-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
            <span className="font-medium text-foreground/85 group-hover/think:text-foreground">
              已深度思考
            </span>
          </>
        )}
        {liveMs !== undefined && liveMs > 0 && (
          <span className="font-mono text-[11.5px] tabular-nums text-muted-foreground">
            · {formatElapsed(liveMs)}
          </span>
        )}
        <ChevronRight
          className="disclosure-chevron size-3.5 shrink-0 text-muted-foreground"
          aria-hidden="true"
        />
      </summary>

      <div className="relative mt-1 ml-[6px] border-l border-border/80 pl-3.5">
        {!streaming && (
          <div className="absolute top-0 right-0">
            <CopyButton text={thinking} label="复制思考过程" iconOnly />
          </div>
        )}
        <div
          ref={scrollRef}
          onScroll={() => {
            const el = scrollRef.current;
            if (!el) return;
            stickRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 24;
          }}
          className="max-h-72 overflow-y-auto pr-8 text-[13px] leading-relaxed whitespace-pre-wrap break-words text-muted-foreground thin-scrollbar"
        >
          {thinking}
        </div>
      </div>
    </details>
  );
}
