// ArtifactPreviewDialog.tsx 提供无边框、零双顶栏的全画幅产物预览窗体，让文档与媒体以 1:1 原生尺度居中呈现。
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
import { formatUserError } from "@/lib/errors";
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
  const [dualView, setDualView] = useState<DualViewMode>("preview");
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
    return previewableList.findIndex((item) => item.download_url === file.download_url);
  }, [file, previewableList]);

  useEffect(() => {
    if (!file) setFullscreen(false);
    setDualView("preview");
  }, [file]);

  // 多产物浏览时支持方向键左右切换（焦点位于输入控件或媒体播放器内时不截获）
  useEffect(() => {
    if (!file || currentIndex < 0 || !onSelectFile) return;
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.metaKey || event.ctrlKey || event.altKey) return;
      const target = event.target as HTMLElement | null;
      if (
        target &&
        (target.tagName === "INPUT" ||
          target.tagName === "TEXTAREA" ||
          target.isContentEditable ||
          target.closest("media-controller, video, audio"))
      ) {
        return;
      }
      if (event.key === "ArrowLeft" && currentIndex > 0) {
        event.preventDefault();
        onSelectFile(previewableList[currentIndex - 1]!);
      } else if (event.key === "ArrowRight" && currentIndex < previewableList.length - 1) {
        event.preventDefault();
        onSelectFile(previewableList[currentIndex + 1]!);
      }
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [currentIndex, file, onSelectFile, previewableList]);

  const handleDownload = async () => {
    if (!file) return;
    setDownloading(true);
    try {
      await downloadAuthenticatedFile(file.download_url, file.name);
    } catch (err) {
      toast.error(formatUserError(err, "下载文件失败"));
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
          "flex flex-col gap-0 overflow-hidden bg-background p-0 shadow-floating ring-0 transition-[width,height,max-width,border-radius] duration-150 ease-out",
          fullscreen
            ? "h-dvh w-screen max-w-none rounded-none"
            : "h-[94dvh] w-[calc(100%-1.5rem)] max-w-[min(96vw,1360px)] rounded-2xl",
        )}
      >
        <DialogHeader className="flex h-11 shrink-0 flex-row items-center justify-between gap-3 bg-background px-4">
          <div className="flex min-w-0 flex-1 items-center gap-2">
            {file && <FileIcon filename={file.name} className="size-4 shrink-0" />}
            <DialogTitle className="truncate text-[13.5px] font-medium text-foreground">
              {file?.name ?? ""}
            </DialogTitle>
            {file && (
              <span className="hidden shrink-0 font-mono text-[11px] tabular-nums text-muted-foreground/80 sm:inline">
                {fileFormatLabel(file.name)} · {formatBytes(file.size)}
              </span>
            )}
          </div>

          <div className="flex shrink-0 items-center gap-1">
            {currentIndex >= 0 && onSelectFile && (
              <div className="mr-1 flex items-center gap-0.5 rounded-full bg-foreground/[0.045] p-0.5 dark:bg-white/[0.06]">
                <Button
                  type="button"
                  size="icon-xs"
                  variant="ghost"
                  aria-label="上一个产物"
                  title="上一个 (←)"
                  disabled={currentIndex <= 0}
                  onClick={() => onSelectFile(previewableList[currentIndex - 1]!)}
                  className="rounded-full"
                >
                  <ChevronLeft className="size-3.5" aria-hidden="true" />
                </Button>
                <span className="px-1.5 font-mono text-[11px] tabular-nums text-muted-foreground">
                  {currentIndex + 1} / {previewableList.length}
                </span>
                <Button
                  type="button"
                  size="icon-xs"
                  variant="ghost"
                  aria-label="下一个产物"
                  title="下一个 (→)"
                  disabled={currentIndex >= previewableList.length - 1}
                  onClick={() => onSelectFile(previewableList[currentIndex + 1]!)}
                  className="rounded-full"
                >
                  <ChevronRight className="size-3.5" aria-hidden="true" />
                </Button>
              </div>
            )}

            {hasDualView && (
              <Tabs value={dualView} onValueChange={(v) => setDualView(v as DualViewMode)}>
                <TabsList className="h-7 rounded-full bg-foreground/[0.045] p-0.5 dark:bg-white/[0.06]">
                  <TabsTrigger value="preview" className="h-6 rounded-full px-2.5 text-xs">
                    预览
                  </TabsTrigger>
                  <TabsTrigger value="code" className="h-6 rounded-full px-2.5 text-xs">
                    代码
                  </TabsTrigger>
                </TabsList>
              </Tabs>
            )}

            <Button
              type="button"
              size="xs"
              variant="ghost"
              disabled={downloading}
              onClick={() => void handleDownload()}
              className="h-7 gap-1.5 rounded-full px-2.5 text-xs text-muted-foreground hover:bg-foreground/[0.05] hover:text-foreground dark:hover:bg-white/[0.07]"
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
              size="icon-xs"
              variant="ghost"
              aria-label={fullscreen ? "退出全屏" : "全屏预览"}
              title={fullscreen ? "退出全屏" : "全屏预览"}
              onClick={() => setFullscreen((v) => !v)}
              className="size-7 rounded-full text-muted-foreground hover:bg-foreground/[0.05] hover:text-foreground dark:hover:bg-white/[0.07]"
            >
              {fullscreen ? (
                <Minimize2 className="size-3.5" aria-hidden="true" />
              ) : (
                <Maximize2 className="size-3.5" aria-hidden="true" />
              )}
            </Button>

            <DialogClose
              aria-label="关闭预览"
              className="flex size-7 cursor-pointer items-center justify-center rounded-full text-muted-foreground transition-colors duration-150 ease-out hover:bg-foreground/[0.05] hover:text-foreground dark:hover:bg-white/[0.07]"
            >
              <X className="size-4" aria-hidden="true" />
            </DialogClose>
          </div>
        </DialogHeader>

        <div className="min-h-0 flex-1 overflow-hidden bg-background">
          {file && (
            <FilePreview
              key={file.download_url}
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
