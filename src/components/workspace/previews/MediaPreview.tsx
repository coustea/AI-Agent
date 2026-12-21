// MediaPreview.tsx 基于 media-chrome/react 渲染原生音视频播放器，非常规封装自动降级至 @libmedia/avplayer-ui。
import { useEffect, useRef, useState, type CSSProperties } from "react";
import { useQuery } from "@tanstack/react-query";
import {
  MediaControlBar,
  MediaController,
  MediaFullscreenButton,
  MediaLoadingIndicator,
  MediaLoopButton,
  MediaMuteButton,
  MediaPipButton,
  MediaPlaybackRateButton,
  MediaPlayButton,
  MediaSeekBackwardButton,
  MediaSeekForwardButton,
  MediaTimeDisplay,
  MediaTimeRange,
  MediaVolumeRange,
} from "media-chrome/react";

import { FileIcon } from "@/components/files/FileIcon";
import { PreviewStatus } from "@/components/workspace/previews/PreviewStatus";
import { authHeaders, fetchAuthenticatedBlob } from "@/lib/api";
import {
  fileFormatLabel,
  formatBytes,
  getExtension,
  previewModeOf,
} from "@/lib/files";
import type { PreviewableFile } from "@/types/api";

const NATIVE_VIDEO_EXTS = new Set([".mp4", ".m4v", ".webm", ".mov", ".ogv"]);
const NATIVE_AUDIO_EXTS = new Set([".mp3", ".wav", ".m4a", ".ogg", ".aac", ".opus", ".flac"]);
export const NATIVE_MEDIA_MAX_BYTES = 100 * 1024 * 1024;

/** 判断媒体文件是否适合走浏览器原生低延迟播放（常规封装且体积 <= 100 MB）。 */
export function shouldUseNativeMedia(filename: string, size: number): boolean {
  const ext = getExtension(filename);
  return (NATIVE_VIDEO_EXTS.has(ext) || NATIVE_AUDIO_EXTS.has(ext)) && size <= NATIVE_MEDIA_MAX_BYTES;
}

const VIDEO_CHROME_STYLE = {
  "--media-primary-color": "#FAF9F5",
  "--media-secondary-color": "rgba(18, 18, 17, 0.78)",
  "--media-control-hover-background": "rgba(255, 255, 255, 0.14)",
  "--media-range-bar-color": "#D97757",
} as CSSProperties;

const AUDIO_CHROME_STYLE = {
  "--media-primary-color": "var(--foreground)",
  "--media-secondary-color": "transparent",
  "--media-control-background": "transparent",
  "--media-control-hover-background": "var(--muted)",
  "--media-range-bar-color": "var(--primary)",
  "--media-range-track-background": "var(--border)",
} as CSSProperties;

/** 非常规容器（.mkv/.avi/.flv 等）、超大文件或原生解码失败时的 WASM 降级播放器。 */
function WasmMediaFallback({
  file,
  onDownload,
}: {
  file: PreviewableFile;
  onDownload?: () => void;
}) {
  const container = useRef<HTMLDivElement>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!container.current) return;
    let disposed = false;
    setError(null);
    let player: { destroy: () => Promise<void> } | null = null;
    const showError = (reason: unknown): void => {
      if (!disposed) setError(reason instanceof Error ? reason.message : String(reason));
    };

    // StrictMode 会立即清理首次 effect；延迟到微任务再实例化，避免销毁与 afterMount 竞态。
    queueMicrotask(() => {
      if (disposed || !container.current) return;
      void (async () => {
        try {
          const { default: AVPlayer } = await import("@libmedia/avplayer-ui");
          if (disposed || !container.current) return;
          const instance = new AVPlayer({
            container: container.current,
            ui: { hasFolder: false, hasHeader: false },
          });
          player = instance;
          instance.on("error", showError);
          await instance.load(new URL(file.download_url, window.location.href).href, {
            ext: getExtension(file.name).slice(1),
            http: { headers: authHeaders() },
          });
        } catch (err) {
          showError(err);
        }
      })();
    });

    return () => {
      disposed = true;
      void player?.destroy().catch(() => undefined);
    };
  }, [file.download_url, file.name]);

  return (
    <div className="flex h-full w-full items-center justify-center bg-sidebar p-3 sm:p-5">
      <div className="relative h-full w-full overflow-hidden rounded-xl bg-[#0B0C0E] shadow-[0_14px_40px_-12px_rgba(0,0,0,0.35)] ring-1 ring-black/10 dark:ring-white/10">
        <div ref={container} className="h-full w-full" />
        <span className="pointer-events-none absolute top-3 left-3 z-10 rounded-md border border-white/15 bg-black/55 px-2 py-0.5 text-[11px] font-medium text-white/85 backdrop-blur-sm">
          兼容解码模式
        </span>
        {error && (
          <div className="absolute inset-0 z-20 bg-sidebar">
            <PreviewStatus kind="error" message={`音视频预览失败：${error}`} onDownload={onDownload} />
          </div>
        )}
      </div>
    </div>
  );
}

/** 原生 <video>/<audio> 播放器：借助 media-chrome/react 提供无障碍控件、倍速、画中画、全屏与键盘快捷键。 */
function NativeMediaPlayer({
  file,
  onDownload,
  onCodecUnsupported,
}: {
  file: PreviewableFile;
  onDownload?: () => void;
  onCodecUnsupported: () => void;
}) {
  const isAudio = previewModeOf(file.name) === "audio";
  const [blobUrl, setBlobUrl] = useState<string | null>(null);

  const blobQuery = useQuery({
    queryKey: ["preview-media-blob", file.download_url],
    queryFn: ({ signal }) => fetchAuthenticatedBlob(file.download_url, signal),
    gcTime: 5 * 60_000,
  });

  useEffect(() => {
    if (!blobQuery.data) {
      setBlobUrl(null);
      return;
    }
    const url = URL.createObjectURL(blobQuery.data);
    setBlobUrl(url);
    return () => URL.revokeObjectURL(url);
  }, [blobQuery.data]);

  if (blobQuery.error) {
    return (
      <PreviewStatus
        kind="error"
        message={blobQuery.error instanceof Error ? blobQuery.error.message : "加载音视频失败"}
        onDownload={onDownload}
      />
    );
  }

  if (blobQuery.isPending || !blobUrl) {
    return <PreviewStatus kind="loading" message={isAudio ? "正在加载音频…" : "正在加载视频…"} />;
  }

  if (isAudio) {
    return (
      <div className="flex h-full w-full items-center justify-center bg-sidebar p-4 sm:p-6">
        <div className="w-full max-w-lg rounded-2xl border border-border bg-card p-6 shadow-sm">
          <div className="mb-5 flex items-center gap-3.5">
            <div className="flex size-12 shrink-0 items-center justify-center rounded-xl border border-border/70 bg-sidebar">
              <FileIcon filename={file.name} className="size-6" />
            </div>
            <div className="min-w-0 flex-1">
              <h3 className="truncate text-sm font-semibold text-foreground">{file.name}</h3>
              <p className="mt-1 font-mono text-xs tabular-nums text-muted-foreground">
                {fileFormatLabel(file.name)} · {formatBytes(file.size)}
              </p>
            </div>
          </div>

          <MediaController audio style={AUDIO_CHROME_STYLE} className="block w-full">
            <audio slot="media" src={blobUrl} preload="auto" onError={onCodecUnsupported} />
            <MediaControlBar className="w-full rounded-xl border border-border/70 bg-sidebar/70 px-1 py-0.5">
              <MediaPlayButton />
              <MediaSeekBackwardButton seekOffset={10} />
              <MediaSeekForwardButton seekOffset={10} />
              <MediaTimeRange />
              <MediaTimeDisplay showDuration />
              <MediaMuteButton />
              <MediaVolumeRange className="hidden sm:inline-flex" />
              <MediaPlaybackRateButton rates={[0.5, 0.75, 1, 1.25, 1.5, 2]} />
              <MediaLoopButton />
            </MediaControlBar>
          </MediaController>
        </div>
      </div>
    );
  }

  return (
    <div className="flex h-full w-full items-center justify-center bg-sidebar p-3 sm:p-5">
      <MediaController
        style={VIDEO_CHROME_STYLE}
        className="h-full max-h-full w-full max-w-full overflow-hidden rounded-xl bg-[#0B0C0E] shadow-[0_14px_40px_-12px_rgba(0,0,0,0.35)] ring-1 ring-black/10 dark:ring-white/10"
      >
        <video
          slot="media"
          src={blobUrl}
          playsInline
          preload="auto"
          onError={onCodecUnsupported}
          className="size-full object-contain"
        />
        <MediaLoadingIndicator slot="centered-chrome" noAutohide />
        <MediaControlBar className="w-full px-1">
          <MediaPlayButton />
          <MediaSeekBackwardButton seekOffset={10} />
          <MediaSeekForwardButton seekOffset={10} />
          <MediaTimeRange />
          <MediaTimeDisplay showDuration />
          <MediaMuteButton />
          <MediaVolumeRange className="hidden sm:inline-flex" />
          <MediaPlaybackRateButton rates={[0.5, 0.75, 1, 1.25, 1.5, 2]} />
          <MediaLoopButton />
          <MediaPipButton />
          <MediaFullscreenButton />
        </MediaControlBar>
      </MediaController>
    </div>
  );
}

/** 音视频预览入口：常规 MP4/WebM/MP3 等走原生低延迟播放器，特殊封装或解码不支持时平滑降级到 WASM。 */
export default function MediaPreview({
  file,
  onDownload,
}: {
  file: PreviewableFile;
  onDownload?: () => void;
}) {
  const [forceWasm, setForceWasm] = useState(false);

  useEffect(() => {
    setForceWasm(false);
  }, [file.download_url, file.name]);

  if (!forceWasm && shouldUseNativeMedia(file.name, file.size)) {
    return (
      <NativeMediaPlayer
        file={file}
        onDownload={onDownload}
        onCodecUnsupported={() => setForceWasm(true)}
      />
    );
  }

  return <WasmMediaFallback file={file} onDownload={onDownload} />;
}
