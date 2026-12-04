import { Component, lazy, Suspense, useEffect, useState, type ReactNode } from "react";

import { MarkdownContent } from "@/components/chat/MarkdownContent";
import { MermaidDiagramBlock } from "@/components/chat/DiagramBlock";
import { PreviewStatus } from "@/components/workspace/previews/PreviewStatus";
import {
  fetchAuthenticatedBlob,
  fetchAuthenticatedText,
  formatBytes,
  isPptxExtension,
  MAX_INLINE_TEXT_PREVIEW_BYTES,
  previewModeOf,
  type PreviewMode,
} from "@/lib/files";
import type { PreviewableFile } from "@/types/api";

const CodePreview = lazy(() => import("@/components/workspace/previews/CodePreview"));
const PdfPreview = lazy(() => import("@/components/workspace/previews/PdfPreview"));
const OfficePreview = lazy(() => import("@/components/workspace/previews/OfficePreview"));
const PresentationPreview = lazy(() => import("@/components/workspace/previews/PresentationPreview"));
const MediaPreview = lazy(() => import("@/components/workspace/previews/MediaPreview"));
const ImagePreview = lazy(() => import("@/components/workspace/previews/ImagePreview"));

export type DualViewMode = "rendered" | "source";

interface FilePreviewProps {
  file: PreviewableFile;
  /** 受控双视图状态（Markdown / HTML / SVG / Mermaid 支持渲染态与源码态切换） */
  dualView: DualViewMode;
  onDownload?: () => void;
}

class PreviewErrorBoundary extends Component<
  { resetKey: string; onDownload?: () => void; children: ReactNode },
  { error: string | null }
> {
  state = { error: null as string | null };

  static getDerivedStateFromError(err: unknown) {
    return { error: err instanceof Error ? err.message : "预览组件渲染异常" };
  }

  componentDidUpdate(prevProps: { resetKey: string }) {
    if (prevProps.resetKey !== this.props.resetKey && this.state.error !== null) {
      this.setState({ error: null });
    }
  }

  render() {
    if (this.state.error) {
      return (
        <PreviewStatus
          kind="error"
          message={`预览渲染失败：${this.state.error}。可下载后使用本地应用打开。`}
          onDownload={this.props.onDownload}
        />
      );
    }
    return this.props.children;
  }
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

/**
 * 通用文件预览组件：根据文件名按需懒加载对应的成熟客户端预览库，
 * 统一处理鉴权拉取、Blob 生命周期清理、体积保护与错误边界。
 */
export function FilePreview({
  file,
  dualView,
  onDownload,
}: FilePreviewProps) {
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [objectUrl, setObjectUrl] = useState<string | null>(null);
  const [fileData, setFileData] = useState<File | null>(null);
  const [textContent, setTextContent] = useState<string | null>(null);

  const mode: PreviewMode = previewModeOf(file.name);

  useEffect(() => {
    setError(null);
    setObjectUrl(null);
    setFileData(null);
    setTextContent(null);

    // 媒体库直接携带鉴权头读取 URL，保留 Range 请求，避免先下载完整视频。
    if (mode === "none" || mode === "video" || mode === "audio") {
      setLoading(false);
      return;
    }

    if (isTextBasedMode(mode) && file.size > MAX_INLINE_TEXT_PREVIEW_BYTES) {
      setLoading(false);
      setError(
        `文件体积为 ${formatBytes(file.size)}，超出在线文本预览上限（${formatBytes(MAX_INLINE_TEXT_PREVIEW_BYTES)}），请直接下载查看。`,
      );
      return;
    }

    const ctrl = new AbortController();
    let createdUrl: string | null = null;
    setLoading(true);

    const load = async () => {
      try {
        if (isTextBasedMode(mode)) {
          const text = await fetchAuthenticatedText(file.download_url, ctrl.signal);
          if (ctrl.signal.aborted) return;
          setTextContent(text);
          if (mode === "svg") {
            createdUrl = URL.createObjectURL(new Blob([text], { type: "image/svg+xml" }));
            setObjectUrl(createdUrl);
          }
        } else if (mode === "pdf" || mode === "office") {
          const blob = await fetchAuthenticatedBlob(file.download_url, ctrl.signal);
          if (ctrl.signal.aborted) return;
          setFileData(new File([blob], file.name, { type: blob.type }));
        } else {
          const blob = await fetchAuthenticatedBlob(file.download_url, ctrl.signal);
          if (ctrl.signal.aborted) return;
          createdUrl = URL.createObjectURL(blob);
          setObjectUrl(createdUrl);
        }
      } catch (err) {
        if ((err as Error).name === "AbortError") return;
        setError(err instanceof Error ? err.message : "加载预览失败");
      } finally {
        if (!ctrl.signal.aborted) {
          setLoading(false);
        }
      }
    };

    void load();
    return () => {
      ctrl.abort();
      if (createdUrl) URL.revokeObjectURL(createdUrl);
    };
  }, [file.download_url, file.name, file.size, mode]);

  const renderViewer = () => {
    if (loading) return <PreviewStatus kind="loading" message="正在加载预览内容…" />;
    if (error) return <PreviewStatus kind="error" message={error} onDownload={onDownload} />;

    if (mode === "image" && objectUrl) {
      return <ImagePreview src={objectUrl} alt={file.name} />;
    }

    if (mode === "svg" && textContent !== null) {
      return dualView === "rendered" && objectUrl ? (
        <ImagePreview src={objectUrl} alt={file.name} surface="light" />
      ) : (
        <CodePreview code={textContent} filename={file.name} />
      );
    }

    if (mode === "video" || mode === "audio") {
      return <MediaPreview file={file} onDownload={onDownload} />;
    }

    if (mode === "pdf" && fileData) {
      return <PdfPreview file={fileData} />;
    }

    if (mode === "office" && fileData) {
      return isPptxExtension(file.name) ? (
        <PresentationPreview file={fileData} onDownload={onDownload} />
      ) : (
        <OfficePreview file={fileData} />
      );
    }

    if (mode === "markdown" && textContent !== null) {
      return dualView === "rendered" ? (
        <div className="h-full overflow-auto overscroll-contain bg-background px-6 py-8 thin-scrollbar [scrollbar-gutter:stable]">
          <div className="mx-auto max-w-[74ch]">
            <MarkdownContent content={textContent} />
          </div>
        </div>
      ) : (
        <CodePreview code={textContent} filename={file.name} />
      );
    }

    if (mode === "mermaid" && textContent !== null) {
      return dualView === "rendered" ? (
        <MermaidDiagramBlock
          code={textContent}
          language="mermaid"
          isIncomplete={false}
          embedded
        />
      ) : (
        <CodePreview code={textContent} filename={file.name} />
      );
    }

    if (mode === "html" && textContent !== null) {
      return dualView === "rendered" ? (
        <iframe
          srcDoc={textContent}
          title={file.name}
          sandbox="allow-scripts"
          referrerPolicy="no-referrer"
          style={{ colorScheme: "light" }}
          className="h-full w-full border-0 bg-white"
        />
      ) : (
        <CodePreview code={textContent} filename={file.name} />
      );
    }

    if ((mode === "code" || mode === "text") && textContent !== null) {
      return <CodePreview code={textContent} filename={file.name} />;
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
      <PreviewErrorBoundary resetKey={file.download_url} onDownload={onDownload}>
        <Suspense fallback={<PreviewStatus kind="loading" message="正在加载预览引擎…" />}>
          {renderViewer()}
        </Suspense>
      </PreviewErrorBoundary>
    </div>
  );
}
