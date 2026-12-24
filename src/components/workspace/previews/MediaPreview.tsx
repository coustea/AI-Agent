// MediaPreview.tsx 提供全画幅无边框视频播放与纯净无框音频播放，非常规封装自动降级至 @libmedia/avplayer-ui。
import { useEffect, useRef, useState, type CSSProperties } from "react";
import { useQuery } from "@tanstack/react-query";
import { Headphones } from "lucide-react";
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

import { PreviewStatus } from "@/components/workspace/previews/PreviewStatus";
import { authHeaders, fetchAuthenticatedBlob } from "@/lib/api";
import { formatUserError } from "@/lib/errors";
import {
  NATIVE_AUDIO_EXTS,
  NATIVE_VIDEO_EXTS,
  fileFormatLabel,
  formatBytes,
  getExtension,
  previewModeOf,
} from "@/lib/files";
import type { PreviewableFile } from "@/types/api";

export const NATIVE_MEDIA_MAX_BYTES = 100 * 1024 * 1024;

/** 判断媒体文件是否适合走浏览器原生低延迟播放（常规封装且体积 <= 100 MB）。 */
export function shouldUseNativeMedia(filename: string, size: number): boolean {
  const ext = getExtension(filename);
  return (NATIVE_VIDEO_EXTS.has(ext) || NATIVE_AUDIO_EXTS.has(ext)) && size <= NATIVE_MEDIA_MAX_BYTES;
}

const VIDEO_CHROME_STYLE = {
  "--media-background-color": "#0B0B0A",
  "--media-primary-color": "#FAF9F5",
  "--media-secondary-color": "transparent",
  "--media-control-background": "transparent",
  "--media-control-hover-background": "rgba(255, 255, 255, 0.14)",
  "--media-range-bar-color": "#D97757",
  "--media-range-track-background": "rgba(255, 255, 255, 0.24)",
  "--media-range-thumb-background": "#FAF9F5",
  "--media-font-family": "var(--font-sans)",
  "--media-control-padding": "9px",
} as CSSProperties;

const AUDIO_CHROME_STYLE = {
  "--media-background-color": "transparent",
  "--media-primary-color": "var(--foreground)",
  "--media-secondary-color": "transparent",
  "--media-control-background": "transparent",
  "--media-control-hover-background": "color-mix(in oklab, var(--foreground) 6%, transparent)",
  "--media-range-bar-color": "var(--primary)",
  "--media-range-track-background": "color-mix(in oklab, var(--foreground) 12%, transparent)",
  "--media-range-thumb-background": "var(--primary)",
  "--media-font-family": "var(--font-sans)",
  "--media-control-padding": "8px",
} as CSSProperties;

const TIME_RANGE_STYLE = {
  flexGrow: 1,
  flexShrink: 1,
  flexBasis: "120px",
  minWidth: "96px",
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
      if (!disposed) setError(formatUserError(reason, "该音视频格式暂不支持在线预览"));
    };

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
    <div className="relative h-full w-full overflow-hidden bg-[#0B0B0A]">
      <div ref={container} className="h-full w-full" />
      <span className="pointer-events-none absolute top-3.5 left-3.5 z-10 rounded-full bg-black/55 px-2.5 py-1 text-[11px] font-medium text-white/85 backdrop-blur-md">
        兼容解码模式
      </span>
      {error && (
        <div className="absolute inset-0 z-20 bg-background">
          <PreviewStatus kind="error" message={`音视频预览失败：${error}`} onDownload={onDownload} />
        </div>
      )}
    </div>
  );
}

/** 原生 <video>/<audio> 播放器：视频全画幅铺满、自动隐藏底部悬浮条；音频净面居中无套盒。 */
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
        message={formatUserError(blobQuery.error, "加载音视频失败")}
        onDownload={onDownload}
      />
    );
  }

  if (blobQuery.isPending || !blobUrl) {
    return <PreviewStatus kind="loading" message={isAudio ? "正在加载音频…" : "正在加载视频…"} />;
  }

  if (isAudio) {
    return (
      <div className="flex h-full w-full items-center justify-center bg-background px-6 py-10">
        <div className="w-full max-w-xl">
          <div className="mb-6 flex items-center gap-4">
            <div className="flex size-12 shrink-0 items-center justify-center rounded-2xl bg-accent-soft text-accent">
              <Headphones className="size-5.5" aria-hidden="true" />
            </div>
            <div className="min-w-0 flex-1">
              <h3 className="truncate font-serif text-[17px] font-semibold tracking-[-0.015em] text-foreground">
                {file.name}
              </h3>
              <p className="mt-0.5 font-mono text-xs tabular-nums text-muted-foreground">
                {fileFormatLabel(file.name)} · {formatBytes(file.size)}
              </p>
            </div>
          </div>

          <MediaController audio style={AUDIO_CHROME_STYLE} className="block w-full bg-transparent">
            <audio slot="media" src={blobUrl} preload="auto" onError={onCodecUnsupported} />
            <MediaControlBar className="flex w-full items-center gap-1 rounded-full bg-secondary/80 px-3 py-1.5">
              <MediaPlayButton className="rounded-full" />
              <MediaSeekBackwardButton seekOffset={10} className="rounded-full" />
              <MediaSeekForwardButton seekOffset={10} className="rounded-full" />
              <MediaTimeRange style={TIME_RANGE_STYLE} className="mx-1" />
              <MediaTimeDisplay showDuration className="px-2 font-mono text-xs tabular-nums" />
              <MediaMuteButton className="rounded-full" />
              <MediaVolumeRange className="hidden w-20 sm:inline-flex" />
              <MediaPlaybackRateButton rates={[0.5, 0.75, 1, 1.25, 1.5, 2]} className="rounded-full font-mono text-xs" />
              <MediaLoopButton className="rounded-full" />
            </MediaControlBar>
          </MediaController>
        </div>
      </div>
    );
  }

  return (
    <MediaController
      autohide="2"
      style={VIDEO_CHROME_STYLE}
      className="block h-full w-full overflow-hidden bg-[#0B0B0A]"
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
      <MediaControlBar className="mx-4 mb-4 flex w-[calc(100%-2rem)] items-center gap-1 rounded-full bg-black/62 px-3 py-1 shadow-[0_8px_24px_rgba(0,0,0,0.45)] backdrop-blur-md">
        <MediaPlayButton className="rounded-full" />
        <MediaSeekBackwardButton seekOffset={10} className="rounded-full" />
        <MediaSeekForwardButton seekOffset={10} className="rounded-full" />
        <MediaTimeRange style={TIME_RANGE_STYLE} className="mx-1.5" />
        <MediaTimeDisplay showDuration className="px-2 font-mono text-xs tabular-nums" />
        <MediaMuteButton className="rounded-full" />
        <MediaVolumeRange className="hidden w-20 sm:inline-flex" />
        <MediaPlaybackRateButton rates={[0.5, 0.75, 1, 1.25, 1.5, 2]} className="rounded-full font-mono text-xs" />
        <MediaLoopButton className="rounded-full" />
        <MediaPipButton className="rounded-full" />
        <MediaFullscreenButton className="rounded-full" />
      </MediaControlBar>
    </MediaController>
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
