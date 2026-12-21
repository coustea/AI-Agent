import { useEffect, useRef, useState } from "react";
import { AlertCircle, Check, Copy } from "lucide-react";
import { useCopyToClipboard } from "usehooks-ts";

import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";

interface CopyButtonProps {
  text: string;
  label: string;
  iconOnly?: boolean;
}

export function CopyButton({
  text,
  label,
  iconOnly = false,
}: CopyButtonProps) {
  const [, copy] = useCopyToClipboard();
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
    const ok = await copy(text);
    setStatus(ok ? "copied" : "error");
    setAnnounceSeq((n) => n + 1);
    scheduleReset(ok ? 1500 : 2000);
  };

  const statusText = status === "copied" ? "已复制" : status === "error" ? "复制失败" : label;
  const liveMessage =
    announceSeq > 0
      ? `${status === "error" ? "复制失败" : "已复制到剪贴板"}${announceSeq % 2 === 1 ? "\u00A0" : ""}`
      : "";

  return (
    <>
      <Button
        type="button"
        variant="ghost"
        size={iconOnly ? "icon-xs" : "xs"}
        aria-label={label}
        title={statusText}
        onClick={(e) => {
          e.stopPropagation();
          void handleCopy();
        }}
        className={cn(
          "text-muted-foreground hover:text-foreground",
          status === "error" && "text-destructive hover:text-destructive",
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
      </Button>
      <span role="status" aria-live="polite" className="sr-only">
        {liveMessage}
      </span>
    </>
  );
}
