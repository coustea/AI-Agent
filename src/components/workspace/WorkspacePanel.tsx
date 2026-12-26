import { memo, useMemo, useState } from "react";
import { AlertCircle, FolderOpen, PanelRightClose, RefreshCw, X } from "lucide-react";
import { toast } from "sonner";

import { FileCard } from "@/components/files/FileCard";
import { Alert, AlertDescription } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { ScrollArea } from "@/components/ui/scroll-area";
import { Skeleton } from "@/components/ui/skeleton";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import { formatUserError } from "@/lib/errors";
import {
  classifyFile,
  downloadAuthenticatedFile,
  previewModeOf,
  type FileCategory,
} from "@/lib/files";
import { formatShortDateTime } from "@/lib/format";
import { cn } from "@/lib/utils";
import type { WorkspaceFile } from "@/types/api";

interface WorkspacePanelProps {
  hasConversation: boolean;
  files: WorkspaceFile[];
  loading: boolean;
  error: string | null;
  newPaths: Set<string>;
  onRefresh: () => void;
  onPreview: (file: WorkspaceFile) => void;
  onCollapseDesktop?: () => void;
  onCloseMobile?: () => void;
}

const FILTER_OPTIONS: { key: "all" | FileCategory; label: string }[] = [
  { key: "all", label: "全部" },
  { key: "document", label: "文档" },
  { key: "slides", label: "课件" },
  { key: "diagram", label: "图解" },
  { key: "code", label: "代码" },
  { key: "image", label: "图片" },
  { key: "video", label: "音视频" },
];

export const WorkspacePanel = memo(function WorkspacePanel({
  hasConversation,
  files,
  loading,
  error,
  newPaths,
  onRefresh,
  onPreview,
  onCollapseDesktop,
  onCloseMobile,
}: WorkspacePanelProps) {
  const [filter, setFilter] = useState<"all" | FileCategory>("all");
  const [downloading, setDownloading] = useState<string | null>(null);

  const counts = useMemo(() => {
    const map: Partial<Record<FileCategory, number>> = {};
    for (const file of files) {
      const cat = classifyFile(file.name);
      map[cat] = (map[cat] ?? 0) + 1;
    }
    return map;
  }, [files]);

  const filterTabs = useMemo(
    () =>
      FILTER_OPTIONS.filter(
        (opt) => opt.key === "all" || opt.key === filter || (counts[opt.key] ?? 0) > 0,
      ),
    [counts, filter],
  );

  const visibleFiles = useMemo(
    () => (filter === "all" ? files : files.filter((f) => classifyFile(f.name) === filter)),
    [files, filter],
  );

  const handleDownload = async (file: WorkspaceFile) => {
    setDownloading(file.download_url);
    try {
      await downloadAuthenticatedFile(file.download_url, file.name);
    } catch (err) {
      toast.error(formatUserError(err, "下载文件失败"));
    } finally {
      setDownloading(null);
    }
  };

  return (
    <aside className="flex h-full w-full flex-col bg-sidebar text-foreground">
      <div className="flex h-13 shrink-0 items-center justify-between border-b border-foreground/[0.05] px-4 dark:border-white/[0.06]">
        <div className="flex items-center gap-2">
          <FolderOpen className="size-4 text-primary" aria-hidden="true" />
          <h2 className="font-serif text-[15px] font-medium">工作区产物</h2>
          {files.length > 0 && (
            <Badge variant="secondary" className="px-1.5 py-0 font-mono text-[10px] tabular-nums">
              {files.length}
            </Badge>
          )}
        </div>

        <div className="flex items-center gap-1">
          <Button
            type="button"
            size="icon-xs"
            variant="ghost"
            disabled={!hasConversation || loading}
            aria-label="刷新工作区文件"
            onClick={onRefresh}
            className="text-muted-foreground hover:text-foreground"
          >
            <RefreshCw className={cn("size-3.5", loading && "animate-spin")} aria-hidden="true" />
          </Button>
          {onCollapseDesktop && (
            <Button
              type="button"
              size="icon-xs"
              variant="ghost"
              aria-label="收起工作区产物面板"
              onClick={onCollapseDesktop}
              className="hidden text-muted-foreground hover:text-foreground xl:inline-flex"
            >
              <PanelRightClose className="size-4" aria-hidden="true" />
            </Button>
          )}
          {onCloseMobile && (
            <Button
              type="button"
              size="icon-xs"
              variant="ghost"
              aria-label="关闭工作区产物面板"
              onClick={onCloseMobile}
              className="text-muted-foreground hover:text-foreground"
            >
              <X className="size-4" aria-hidden="true" />
            </Button>
          )}
        </div>
      </div>

      <div className="shrink-0 overflow-x-auto border-b border-foreground/[0.05] px-3 py-2 dark:border-white/[0.06] thin-scrollbar">
        <ToggleGroup
          type="single"
          value={filter}
          onValueChange={(next) => {
            if (next) setFilter(next as "all" | FileCategory);
          }}
          aria-label="产物分类筛选"
          className="gap-1 bg-transparent p-0"
        >
          {filterTabs.map((opt) => {
            const count = opt.key === "all" ? files.length : (counts[opt.key] ?? 0);
            return (
              <ToggleGroupItem
                key={opt.key}
                value={opt.key}
                className="shrink-0 rounded-full px-2.5 py-1 text-xs data-[state=on]:bg-accent-soft data-[state=on]:text-accent data-[state=on]:shadow-none"
              >
                <span>{opt.label}</span>
                {count > 0 && opt.key !== "all" && (
                  <span className="font-mono text-[10px] opacity-75 tabular-nums">{count}</span>
                )}
              </ToggleGroupItem>
            );
          })}
        </ToggleGroup>
      </div>

      <ScrollArea className="min-h-0 flex-1">
        <div className="p-3">
          {!hasConversation ? (
            <div className="rounded-2xl bg-muted/45 px-4 py-10 text-center text-xs leading-relaxed text-muted-foreground">
              开始对话后，Agent 在当前会话工作区下生成的文档、课件、图解和视频会同步到这里。
            </div>
          ) : loading && files.length === 0 ? (
            <div className="space-y-2">
              <Skeleton className="h-18 w-full rounded-2xl" />
              <Skeleton className="h-18 w-full rounded-2xl" />
            </div>
          ) : error ? (
            <Alert variant="destructive">
              <AlertCircle aria-hidden="true" />
              <AlertDescription>{error}</AlertDescription>
            </Alert>
          ) : visibleFiles.length === 0 ? (
            <div className="rounded-2xl bg-muted/45 px-4 py-10 text-center text-xs leading-relaxed text-muted-foreground">
              {files.length === 0
                ? "当前工作区暂无产物。你可以让 Mentorly 生成复习笔记、PPT 课件或讲解视频。"
                : "当前分类下暂无匹配文件。"}
            </div>
          ) : (
            <ul className="space-y-2">
              {visibleFiles.map((file) => {
                const canPreview = previewModeOf(file.name) !== "none";
                return (
                  <li key={file.download_url}>
                    <FileCard
                      filename={file.name}
                      size={file.size}
                      variant="workspace"
                      isNew={newPaths.has(file.download_url)}
                      meta={[formatShortDateTime(file.modified_at)].filter(Boolean).join(" · ")}
                      busy={downloading === file.download_url}
                      onPrimaryAction={() =>
                        canPreview ? onPreview(file) : void handleDownload(file)
                      }
                      onPreview={canPreview ? () => onPreview(file) : undefined}
                      onDownload={() => void handleDownload(file)}
                    />
                  </li>
                );
              })}
            </ul>
          )}
        </div>
      </ScrollArea>
    </aside>
  );
});
