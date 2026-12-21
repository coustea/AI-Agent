// FilePreview.tsx 按文件类型分发成熟预览库，使用 TanStack Query 拉取数据并用 react-error-boundary 兜底异常。
import { lazy, Suspense, useEffect, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { ExternalLink, Moon, RotateCw, Sun } from "lucide-react";
import { ErrorBoundary } from "react-error-boundary";

import { MermaidDiagramBlock } from "@/components/chat/DiagramBlock";
import { HtmlSandboxFrame } from "@/components/chat/HtmlSandboxFrame";
import { MarkdownContent } from "@/components/chat/MarkdownContent";
import { Button } from "@/components/ui/button";
import { PreviewStatus } from "@/components/workspace/previews/PreviewStatus";
import { useTheme } from "@/hooks/useTheme";
import { fetchAuthenticatedBlob, fetchAuthenticatedText } from "@/lib/api";
import {
  formatBytes,
  MAX_INLINE_TEXT_PREVIEW_BYTES,
  previewModeOf,
  type PreviewMode,
} from "@/lib/files";
import { nextCanvasTheme, openHtmlInNewTab, type HtmlCanvasTheme } from "@/lib/htmlDiagram";
import type { PreviewableFile } from "@/types/api";

const CodePreview = lazy(() => import("@/components/workspace/previews/CodePreview"));
const PdfPreview = lazy(() => import("@/components/workspace/previews/PdfPreview"));
const OfficePreview = lazy(() => import("@/components/workspace/previews/OfficePreview"));
const MediaPreview = lazy(() => import("@/components/workspace/previews/MediaPreview"));
const ImagePreview = lazy(() => import("@/components/workspace/previews/ImagePreview"));

export type DualViewMode = "preview" | "code";

interface FilePreviewProps {
  file: PreviewableFile;
  /** 受控双视图状态（Markdown / HTML / SVG / Mermaid 支持渲染态与源码态切换）。 */
  dualView: DualViewMode;
  onDownload?: () => void;
}

export function supportsDualView(mode: PreviewMode): boolean {
  return mode === "markdown" || mode === "mermaid" || mode === "html" || mode === "svg";
}

function isTextBasedMode(mode: PreviewMode): boolean {
  return (
    mode === "markdown" ||
    mode === "mermaid" ||
    mode === "html" ||
    mode === "svg" ||
    mode === "code" ||
    mode === "text"
  );
}

type LoadedPreviewData =
  | { kind: "text"; text: string }
  | { kind: "file"; file: File }
  | { kind: "blob"; blob: Blob };

function WorkspaceHtmlViewer({ code, title }: { code: string; title: string }) {
  const { isDark: docDark } = useTheme();
  const [canvasTheme, setCanvasTheme] = useState<HtmlCanvasTheme>("auto");
  const [reloadKey, setReloadKey] = useState(0);
  const effectiveDark = canvasTheme === "auto" ? docDark : canvasTheme === "dark";

  return (
    <div className="flex h-full min-h-0 flex-col">
      <div className="flex h-9 shrink-0 items-center justify-between gap-2 border-b border-border/70 bg-sidebar/70 px-3 text-xs text-muted-foreground">
        <span className="truncate">沙箱安全预览</span>
        <div className="flex items-center gap-1">
          <Button
            type="button"
            variant="ghost"
            size="xs"
            onClick={() => setCanvasTheme((prev) => nextCanvasTheme(prev, docDark))}
            aria-label={effectiveDark ? "切换为浅色预览画布" : "切换为深色预览画布"}
            title={effectiveDark ? "切换为浅色画布" : "切换为深色画布"}
            className="h-6 text-[11px] text-muted-foreground hover:text-foreground"
          >
            {effectiveDark ? <Sun className="size-3" aria-hidden="true" /> : <Moon className="size-3" aria-hidden="true" />}
            <span>{effectiveDark ? "深色画布" : "浅色画布"}</span>
          </Button>
          <Button
            type="button"
            variant="ghost"
            size="xs"
            onClick={() => setReloadKey((n) => n + 1)}
            aria-label="重新运行 HTML"
            title="重新运行"
            className="h-6 text-[11px] text-muted-foreground hover:text-foreground"
          >
            <RotateCw className="size-3" aria-hidden="true" />
            <span>重载</span>
          </Button>
          <Button
            type="button"
            variant="ghost"
            size="xs"
            onClick={() => openHtmlInNewTab(code, effectiveDark)}
            aria-label="在新标签页中打开 HTML"
            title="新标签页打开"
            className="h-6 text-[11px] text-muted-foreground hover:text-foreground"
          >
            <ExternalLink className="size-3" aria-hidden="true" />
            <span>新标签页</span>
          </Button>
        </div>
      </div>
      <div className="min-h-0 flex-1">
        <HtmlSandboxFrame
          code={code}
          title={title}
          strictCsp={false}
          autoHeight={false}
          canvasTheme={canvasTheme}
          reloadKey={reloadKey}
          onReload={() => setReloadKey((n) => n + 1)}
        />
      </div>
    </div>
  );
}

/**
 * 通用文件预览组件：根据文件名按需懒加载成熟预览库（CodeMirror / EmbedPDF / FileViewer / MediaChrome / Lightbox）。
 */
export function FilePreview({
  file,
  dualView,
  onDownload,
}: FilePreviewProps) {
  const mode: PreviewMode = previewModeOf(file.name);
  const textTooLarge = isTextBasedMode(mode) && file.size > MAX_INLINE_TEXT_PREVIEW_BYTES;
  const needsFetch = mode !== "none" && mode !== "video" && mode !== "audio" && !textTooLarge;

  const { data, isPending, error } = useQuery<LoadedPreviewData>({
    queryKey: ["file-preview", file.download_url, mode],
    enabled: needsFetch,
    gcTime: 5 * 60_000,
    queryFn: async ({ signal }) => {
      if (isTextBasedMode(mode)) {
        return { kind: "text", text: await fetchAuthenticatedText(file.download_url, signal) };
      }
      const blob = await fetchAuthenticatedBlob(file.download_url, signal);
      if (mode === "pdf" || mode === "office") {
        return { kind: "file", file: new File([blob], file.name, { type: blob.type }) };
      }
      return { kind: "blob", blob };
    },
  });

  const [objectUrl, setObjectUrl] = useState<string | null>(null);

  useEffect(() => {
    if (!data) {
      setObjectUrl(null);
      return;
    }
    let url: string | null = null;
    if (data.kind === "blob") {
      url = URL.createObjectURL(data.blob);
    } else if (data.kind === "text" && mode === "svg") {
      url = URL.createObjectURL(new Blob([data.text], { type: "image/svg+xml" }));
    }
    setObjectUrl(url);
    return () => {
      if (url) URL.revokeObjectURL(url);
    };
  }, [data, mode]);

  const renderViewer = () => {
    if (textTooLarge) {
      return (
        <PreviewStatus
          kind="error"
          message={`文件体积为 ${formatBytes(file.size)}，超出在线文本预览上限（${formatBytes(MAX_INLINE_TEXT_PREVIEW_BYTES)}），请直接下载查看。`}
          onDownload={onDownload}
        />
      );
    }
    if (mode === "video" || mode === "audio") {
      return <MediaPreview file={file} onDownload={onDownload} />;
    }
    if (needsFetch && isPending) {
      return <PreviewStatus kind="loading" message="正在加载预览内容…" />;
    }
    if (error) {
      return (
        <PreviewStatus
          kind="error"
          message={error instanceof Error ? error.message : "加载预览失败"}
          onDownload={onDownload}
        />
      );
    }

    if (mode === "image" && objectUrl) {
      return <ImagePreview src={objectUrl} alt={file.name} />;
    }
    if (mode === "pdf" && data?.kind === "file") {
      return <PdfPreview file={data.file} />;
    }
    if (mode === "office" && data?.kind === "file") {
      return <OfficePreview file={data.file} />;
    }
    if (data?.kind === "text") {
      if (mode === "svg") {
        return dualView === "preview" && objectUrl ? (
          <ImagePreview src={objectUrl} alt={file.name} surface="light" />
        ) : (
          <CodePreview code={data.text} filename={file.name} />
        );
      }
      if (mode === "markdown") {
        return dualView === "preview" ? (
          <div className="h-full overflow-auto overscroll-contain bg-background px-6 py-8 thin-scrollbar [scrollbar-gutter:stable]">
            <div className="mx-auto max-w-[74ch]">
              <MarkdownContent content={data.text} />
            </div>
          </div>
        ) : (
          <CodePreview code={data.text} filename={file.name} />
        );
      }
      if (mode === "mermaid") {
        return dualView === "preview" ? (
          <MermaidDiagramBlock code={data.text} language="mermaid" isIncomplete={false} embedded />
        ) : (
          <CodePreview code={data.text} filename={file.name} />
        );
      }
      if (mode === "html") {
        return dualView === "preview" ? (
          <WorkspaceHtmlViewer code={data.text} title={file.name} />
        ) : (
          <CodePreview code={data.text} filename={file.name} />
        );
      }
      if (mode === "code" || mode === "text") {
        return <CodePreview code={data.text} filename={file.name} />;
      }
    }

    return (
      <PreviewStatus
        kind="empty"
        message="该文件格式暂不支持内联预览，可下载后使用本地应用打开。"
        onDownload={onDownload}
      />
    );
  };

  return (
    <div className="h-full min-h-0 overflow-hidden">
      <ErrorBoundary
        resetKeys={[file.download_url]}
        fallbackRender={({ error: boundaryError }) => (
          <PreviewStatus
            kind="error"
            message={`预览渲染失败：${boundaryError instanceof Error ? boundaryError.message : "预览组件渲染异常"}。可下载后使用本地应用打开。`}
            onDownload={onDownload}
          />
        )}
      >
        <Suspense fallback={<PreviewStatus kind="loading" message="正在加载预览引擎…" />}>
          {renderViewer()}
        </Suspense>
      </ErrorBoundary>
    </div>
  );
}
