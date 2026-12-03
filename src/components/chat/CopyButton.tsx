import { useEffect, useRef, useState } from "react";
import { AlertCircle, Check, Copy } from "lucide-react";

import { cn } from "@/lib/utils";

interface CopyButtonProps {
  text: string;
  label?: string;
  iconOnly?: boolean;
  className?: string;
}

export function CopyButton({
  text,
  label = "复制",
  iconOnly = false,
  className,
}: CopyButtonProps) {
  const [status, setStatus] = useState<"idle" | "copied" | "error">("idle");
  const [announceSeq, setAnnounceSeq] = useState(0);
  const timerRef = useRef<number | null>(null);

  useEffect(
    () => () => {
      if (timerRef.current !== null) window.clearTimeout(timerRef.current);
    },
    [],
  );

  const scheduleReset = (delayMs: number) => {
    if (timerRef.current !== null) window.clearTimeout(timerRef.current);
    timerRef.current = window.setTimeout(() => {
      timerRef.current = null;
      setStatus("idle");
    }, delayMs);
  };

  const handleCopy = async () => {
    try {
      await navigator.clipboard.writeText(text);
      setStatus("copied");
      setAnnounceSeq((n) => n + 1);
      scheduleReset(1500);
    } catch {
      setStatus("error");
      setAnnounceSeq((n) => n + 1);
      scheduleReset(2000);
    }
  };

  const statusText = status === "copied" ? "已复制" : status === "error" ? "复制失败" : label;
  const liveMessage =
    announceSeq > 0
      ? `${status === "error" ? "复制失败" : "已复制到剪贴板"}${announceSeq % 2 === 1 ? "\u00A0" : ""}`
      : "";

  return (
    <>
      <button
        type="button"
        aria-label={label}
        title={statusText}
        onClick={(e) => {
          e.stopPropagation();
          void handleCopy();
        }}
        className={cn(
          "inline-flex items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-muted hover:text-foreground",
          iconOnly ? "size-7" : "h-7 gap-1 px-2 text-xs",
          status === "error" && "text-destructive hover:text-destructive",
          className,
        )}
      >
        {status === "copied" ? (
          <Check className={cn("size-3.5", iconOnly && "text-foreground")} aria-hidden="true" />
        ) : status === "error" ? (
          <AlertCircle className="size-3.5" aria-hidden="true" />
        ) : (
          <Copy className="size-3.5" aria-hidden="true" />
        )}
        {!iconOnly && <span>{statusText}</span>}
      </button>
      <span role="status" aria-live="polite" className="sr-only">
        {liveMessage}
      </span>
    </>
  );
}
