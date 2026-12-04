import { useEffect, useMemo, useState } from "react";
import {
  ChevronLeft,
  ChevronRight,
  Download,
  Loader2,
  Maximize2,
  Minimize2,
  X,
} from "lucide-react";
import { toast } from "sonner";

import { FileIcon } from "@/components/files/FileIcon";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogClose,
  DialogContent,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import {
  FilePreview,
  supportsDualView,
  type DualViewMode,
} from "@/components/workspace/previews/FilePreview";
import {
  downloadAuthenticatedFile,
  fileFormatLabel,
  formatBytes,
  previewModeOf,
  type PreviewMode,
} from "@/lib/files";
import { cn } from "@/lib/utils";
import type { PreviewableFile } from "@/types/api";

interface ArtifactPreviewDialogProps {
  file: PreviewableFile | null;
  files?: PreviewableFile[];
  onSelectFile?: (file: PreviewableFile) => void;
  onClose: () => void;
}

export function ArtifactPreviewDialog({
  file,
  files,
  onSelectFile,
  onClose,
}: ArtifactPreviewDialogProps) {
  const [dualView, setDualView] = useState<DualViewMode>("rendered");
  const [fullscreen, setFullscreen] = useState(false);
  const [downloading, setDownloading] = useState(false);

  const mode: PreviewMode = file ? previewModeOf(file.name) : "none";
  const hasDualView = supportsDualView(mode);

  const previewableList = useMemo(
    () => (files ?? []).filter((item) => previewModeOf(item.name) !== "none"),
    [files],
  );
  const currentIndex = useMemo(() => {
    if (!file || previewableList.length <= 1) return -1;
    return previewableList.findIndex((item) => file.id ? item.id === file.id : item.download_url === file.download_url);
  }, [file, previewableList]);

  useEffect(() => {
    if (!file) setFullscreen(false);
    setDualView("rendered");
  }, [file]);

  const handleDownload = async () => {
    if (!file) return;
    setDownloading(true);
    try {
      await downloadAuthenticatedFile(file.download_url, file.name);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "下载文件失败");
    } finally {
      setDownloading(false);
    }
  };

  return (
    <Dialog open={Boolean(file)} onOpenChange={(o) => !o && onClose()}>
      <DialogContent
        showCloseButton={false}
        onEscapeKeyDown={(event) => {
          if (document.fullscreenElement) event.preventDefault();
        }}
        className={cn(
          "flex flex-col gap-0 overflow-hidden p-0 transition-[width,height,max-width] duration-150",
          fullscreen
            ? "h-[95dvh] w-[98vw] max-w-none"
            : "h-[86dvh] w-full max-w-[min(94vw,1160px)]",
        )}
      >
        <DialogHeader className="flex shrink-0 flex-row items-center justify-between gap-3 border-b border-border/70 px-4 py-3">
          <div className="flex min-w-0 items-center gap-2.5">
            {file && <FileIcon filename={file.name} className="size-5 shrink-0" />}
            <div className="min-w-0">
              <DialogTitle className="truncate text-sm font-semibold">
                {file?.name ?? ""}
              </DialogTitle>
              {file && (
                <p className="mt-0.5 truncate font-mono text-[11px] tabular-nums text-muted-foreground">
                  {file.path && file.path !== file.name ? `${file.path} · ` : ""}
                  {fileFormatLabel(file.name)} · {formatBytes(file.size)}
                </p>
              )}
            </div>
          </div>

          <div className="flex shrink-0 items-center gap-1.5">
            {currentIndex >= 0 && onSelectFile && (
              <div className="mr-1 flex items-center gap-0.5 rounded-lg border border-border bg-sidebar p-0.5">
                <Button
                  type="button"
                  size="icon"
                  variant="ghost"
                  aria-label="上一个产物"
                  disabled={currentIndex <= 0}
                  onClick={() => onSelectFile(previewableList[currentIndex - 1]!)}
                  className="size-7"
                >
                  <ChevronLeft className="size-3.5" aria-hidden="true" />
                </Button>
                <span className="px-1.5 font-mono text-[11px] tabular-nums text-muted-foreground">
                  {currentIndex + 1} / {previewableList.length}
                </span>
                <Button
                  type="button"
                  size="icon"
                  variant="ghost"
                  aria-label="下一个产物"
                  disabled={currentIndex >= previewableList.length - 1}
                  onClick={() => onSelectFile(previewableList[currentIndex + 1]!)}
                  className="size-7"
                >
                  <ChevronRight className="size-3.5" aria-hidden="true" />
                </Button>
              </div>
            )}

            {hasDualView && (
              <Tabs value={dualView} onValueChange={(v) => setDualView(v as DualViewMode)}>
                <TabsList className="h-8">
                  <TabsTrigger value="rendered" className="h-6 px-2.5 text-xs">
                    {mode === "svg" || mode === "mermaid" ? "视图" : "渲染"}
                  </TabsTrigger>
                  <TabsTrigger value="source" className="h-6 px-2.5 text-xs">
                    源码
                  </TabsTrigger>
                </TabsList>
              </Tabs>
            )}

            <Button
              type="button"
              size="sm"
              variant="outline"
              disabled={downloading}
              onClick={() => void handleDownload()}
              className="h-8 gap-1.5 text-xs"
            >
              {downloading ? (
                <Loader2 className="size-3.5 animate-spin" aria-hidden="true" />
              ) : (
                <Download className="size-3.5" aria-hidden="true" />
              )}
              <span className="hidden sm:inline">下载</span>
            </Button>

            <Button
              type="button"
              size="icon"
              variant="ghost"
              aria-label={fullscreen ? "退出全屏" : "全屏预览"}
              title={fullscreen ? "退出全屏" : "全屏预览"}
              onClick={() => setFullscreen((v) => !v)}
              className="size-8 text-muted-foreground hover:text-foreground"
            >
              {fullscreen ? (
                <Minimize2 className="size-4" aria-hidden="true" />
              ) : (
                <Maximize2 className="size-4" aria-hidden="true" />
              )}
            </Button>

            <DialogClose
              aria-label="关闭预览"
              className="flex size-8 items-center justify-center rounded-lg border border-transparent text-muted-foreground transition-colors hover:border-border hover:bg-muted hover:text-foreground"
            >
              <X className="size-4" aria-hidden="true" />
            </DialogClose>
          </div>
        </DialogHeader>

        <div className="min-h-0 flex-1 overflow-hidden bg-background">
          {file && (
            <FilePreview
              key={file.id ?? file.download_url}
              file={file}
              dualView={dualView}
              onDownload={() => void handleDownload()}
            />
          )}
        </div>
      </DialogContent>
    </Dialog>
  );
}
