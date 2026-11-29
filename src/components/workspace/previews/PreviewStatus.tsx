import { useEffect, useState } from "react";
import { AlertCircle, Download, Loader2 } from "lucide-react";

import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";

interface PreviewStatusProps {
  kind: "loading" | "error" | "empty";
  message: string;
  onDownload?: () => void;
  className?: string;
}

/** 统一预览状态反馈（加载中 / 渲染失败 / 不支持内联预览）。 */
export function PreviewStatus({ kind, message, onDownload, className }: PreviewStatusProps) {
  if (kind === "loading") {
    return (
      <div
        className={cn(
          "flex h-full min-h-[240px] items-center justify-center gap-2 text-xs text-muted-foreground",
          className,
        )}
      >
        <Loader2 className="size-4 animate-spin" aria-hidden="true" />
        <span>{message}</span>
      </div>
    );
  }

  if (kind === "error") {
    return (
      <div className={cn("flex h-full min-h-[240px] items-center justify-center p-6", className)}>
        <div className="flex max-w-lg flex-col items-start gap-3 rounded-xl border border-destructive/40 bg-destructive-subtle p-4 text-xs text-destructive">
          <div className="flex items-start gap-2">
            <AlertCircle className="mt-0.5 size-4 shrink-0" aria-hidden="true" />
            <span className="leading-relaxed">{message}</span>
          </div>
          {onDownload && (
            <Button
              type="button"
              size="sm"
              variant="outline"
              onClick={onDownload}
              className="h-7 gap-1.5 border-destructive/30 bg-background text-xs text-foreground hover:bg-muted"
            >
              <Download className="size-3.5" aria-hidden="true" />
              <span>下载到本地查看</span>
            </Button>
          )}
        </div>
      </div>
    );
  }

  return (
    <div
      className={cn(
        "flex h-full min-h-[240px] flex-col items-center justify-center gap-3 p-6 text-center text-xs text-muted-foreground",
        className,
      )}
    >
      <span className="max-w-md leading-relaxed">{message}</span>
      {onDownload && (
        <Button type="button" size="sm" variant="outline" onClick={onDownload} className="h-8 gap-1.5 text-xs">
          <Download className="size-3.5" aria-hidden="true" />
          <span>下载文件</span>
        </Button>
      )}
    </div>
  );
}

/** 订阅文档根节点的 `.dark` 类名，供第三方预览库同步深浅色主题。 */
export function useDocumentDarkMode(): boolean {
  const [dark, setDark] = useState(() =>
    typeof document !== "undefined" ? document.documentElement.classList.contains("dark") : false,
  );

  useEffect(() => {
    const root = document.documentElement;
    const sync = () => setDark(root.classList.contains("dark"));
    sync();
    const observer = new MutationObserver(sync);
    observer.observe(root, { attributes: true, attributeFilter: ["class"] });
    return () => observer.disconnect();
  }, []);

  return dark;
}
