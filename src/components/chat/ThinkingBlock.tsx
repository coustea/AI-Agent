import { useEffect, useRef, useState } from "react";
import * as CollapsiblePrimitive from "@radix-ui/react-collapsible";
import { Brain, ChevronDown, ChevronRight, Loader2 } from "lucide-react";

import { CopyButton } from "@/components/chat/CopyButton";
import { formatElapsed } from "@/lib/files";

export function ThinkingBlock({
  thinking,
  thinkingMs,
  streaming,
}: {
  thinking: string;
  thinkingMs?: number;
  streaming: boolean;
}) {
  const [open, setOpen] = useState(streaming);
  const manualRef = useRef(false);

  useEffect(() => {
    if (manualRef.current) return;
    setOpen(streaming);
  }, [streaming]);

  if (!thinking.trim()) return null;

  const handleOpenChange = (next: boolean) => {
    manualRef.current = true;
    setOpen(next);
  };

  return (
    <CollapsiblePrimitive.Root open={open} onOpenChange={handleOpenChange} className="my-1.5">
      <CollapsiblePrimitive.CollapsibleTrigger asChild>
        <button
          type="button"
          className="group/think inline-flex max-w-full items-center gap-1.5 rounded-lg py-1 text-left text-[13px] text-muted-foreground transition-colors hover:text-foreground"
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
              {thinkingMs !== undefined && thinkingMs > 0 && (
                <span className="font-mono text-[11.5px] tabular-nums text-muted-foreground">
                  · {formatElapsed(thinkingMs)}
                </span>
              )}
            </>
          )}
          {open ? (
            <ChevronDown className="size-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
          ) : (
            <ChevronRight className="size-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
          )}
        </button>
      </CollapsiblePrimitive.CollapsibleTrigger>

      <CollapsiblePrimitive.CollapsibleContent>
        <div className="relative mt-1 ml-[6px] border-l border-border/80 pl-3.5">
          {!streaming && (
            <div className="absolute top-0 right-0">
              <CopyButton text={thinking} label="复制思考过程" iconOnly />
            </div>
          )}
          <div className="max-h-72 overflow-y-auto pr-8 text-[13px] leading-relaxed whitespace-pre-wrap break-words text-muted-foreground">
            {thinking}
          </div>
        </div>
      </CollapsiblePrimitive.CollapsibleContent>
    </CollapsiblePrimitive.Root>
  );
}
