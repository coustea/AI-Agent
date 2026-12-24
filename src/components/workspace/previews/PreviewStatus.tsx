// PreviewStatus.tsx 统一预览加载、错误与空状态的无硬边框柔和提示卡。
import { AlertCircle, Download, FileQuestion, Loader2 } from "lucide-react";

import { Button } from "@/components/ui/button";

interface PreviewStatusProps {
  kind: "loading" | "error" | "empty";
  message: string;
  onDownload?: () => void;
}

/** 统一预览状态反馈（加载中 / 渲染失败 / 不支持内联预览）。 */
export function PreviewStatus({ kind, message, onDownload }: PreviewStatusProps) {
  if (kind === "loading") {
    return (
      <div className="flex h-full min-h-[260px] flex-col items-center justify-center gap-2.5 text-xs text-muted-foreground">
        <Loader2 className="size-5 animate-spin text-primary" aria-hidden="true" />
        <span>{message}</span>
      </div>
    );
  }

  if (kind === "error") {
    return (
      <div className="flex h-full min-h-[260px] items-center justify-center p-6">
        <div className="flex max-w-md flex-col items-start gap-3.5 rounded-2xl bg-destructive-subtle/55 p-5 text-xs text-destructive shadow-card dark:bg-destructive-subtle/30">
          <div className="flex items-start gap-2.5">
            <AlertCircle className="mt-0.5 size-4 shrink-0" aria-hidden="true" />
            <span className="leading-relaxed">{message}</span>
          </div>
          {onDownload && (
            <Button
              type="button"
              size="sm"
              variant="secondary"
              onClick={onDownload}
              className="h-8 gap-1.5 rounded-full bg-card px-3.5 text-xs text-foreground shadow-control hover:bg-card/90"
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
    <div className="flex h-full min-h-[260px] flex-col items-center justify-center gap-3.5 p-6 text-center text-xs text-muted-foreground">
      <span className="flex size-11 items-center justify-center rounded-2xl bg-card text-muted-foreground shadow-control">
        <FileQuestion className="size-5" aria-hidden="true" />
      </span>
      <span className="max-w-sm leading-relaxed">{message}</span>
      {onDownload && (
        <Button
          type="button"
          size="sm"
          variant="secondary"
          onClick={onDownload}
          className="h-8 gap-1.5 rounded-full bg-card px-4 text-xs text-foreground shadow-control hover:bg-card/90"
        >
          <Download className="size-3.5" aria-hidden="true" />
          <span>下载文件</span>
        </Button>
      )}
    </div>
  );
}
