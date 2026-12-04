import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type CSSProperties,
  type SyntheticEvent,
} from "react";
import {
  Check,
  Maximize,
  Minimize,
  Pause,
  PictureInPicture2,
  Play,
  Repeat,
  RotateCcw,
  RotateCw,
  Volume2,
  VolumeX,
} from "lucide-react";

import { FileIcon } from "@/components/files/FileIcon";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { PreviewStatus } from "@/components/workspace/previews/PreviewStatus";
import { TOOLBAR_FOCUSGROUP_ATTRS, useToolbarFocus } from "@/hooks/useToolbarFocus";
import { authHeaders } from "@/lib/api";
import {
  fetchAuthenticatedBlob,
  fileFormatLabel,
  formatBytes,
  getExtension,
  previewModeOf,
} from "@/lib/files";
import { cn } from "@/lib/utils";
import type { PreviewableFile } from "@/types/api";

export const NATIVE_VIDEO_EXTS = new Set([".mp4", ".m4v", ".webm", ".mov", ".ogv"]);
export const NATIVE_AUDIO_EXTS = new Set([".mp3", ".wav", ".m4a", ".ogg", ".aac", ".opus", ".flac"]);
export const NATIVE_MEDIA_MAX_BYTES = 100 * 1024 * 1024;

const PLAYBACK_RATES = [0.5, 0.75, 1, 1.25, 1.5, 2] as const;

export function shouldUseNativeMedia(filename: string, size: number): boolean {
  const ext = getExtension(filename);
  const supported = NATIVE_VIDEO_EXTS.has(ext) || NATIVE_AUDIO_EXTS.has(ext);
  return supported && size <= NATIVE_MEDIA_MAX_BYTES;
}

export function formatMediaTime(seconds: number): string {
  if (!Number.isFinite(seconds) || seconds < 0) return "00:00";
  const total = Math.floor(seconds);
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  const mm = String(m).padStart(2, "0");
  const ss = String(s).padStart(2, "0");
  return h > 0 ? `${h}:${mm}:${ss}` : `${mm}:${ss}`;
}

function isInteractiveShortcutSkipTarget(target: EventTarget | null): boolean {
  if (!(target instanceof Element)) return false;
  return Boolean(
    target.closest(
      'input, textarea, select, [contenteditable="true"], [contenteditable=""], [role="toolbar"]',
    ),
  );
}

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

    // StrictMode 会立即清理首次 effect；避免创建后立刻异步销毁 UI，导致库的 afterMount 访问已销毁状态。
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

/** 原生 <video>/<audio> 双区播放器：即时起播、无调试遮罩、控件零遮挡视频画面。 */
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
  const videoFrameRef = useRef<HTMLDivElement>(null);
  const mediaRef = useRef<HTMLVideoElement | HTMLAudioElement | null>(null);
  const toolbarRef = useToolbarFocus<HTMLDivElement>();
  const hideHudTimerRef = useRef<number | null>(null);

  const [blobUrl, setBlobUrl] = useState<string | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [loadingBlob, setLoadingBlob] = useState(true);
  const [ready, setReady] = useState(false);
  const [playing, setPlaying] = useState(false);
  const [currentTime, setCurrentTime] = useState(0);
  const [duration, setDuration] = useState(0);
  const [bufferedPct, setBufferedPct] = useState(0);
  const [volume, setVolume] = useState(1);
  const [muted, setMuted] = useState(false);
  const [playbackRate, setPlaybackRate] = useState(1);
  const [loop, setLoop] = useState(false);
  const [isFullscreen, setIsFullscreen] = useState(false);
  const [showFullscreenHud, setShowFullscreenHud] = useState(true);

  const pipSupported =
    !isAudio && typeof document !== "undefined" && Boolean(document.pictureInPictureEnabled);

  useEffect(() => {
    const ctrl = new AbortController();
    let createdUrl: string | null = null;
    setLoadingBlob(true);
    setLoadError(null);
    setBlobUrl(null);
    setReady(false);
    setPlaying(false);
    setCurrentTime(0);
    setDuration(0);
    setBufferedPct(0);

    const run = async () => {
      try {
        const blob = await fetchAuthenticatedBlob(file.download_url, ctrl.signal);
        if (ctrl.signal.aborted) return;
        createdUrl = URL.createObjectURL(blob);
        setBlobUrl(createdUrl);
      } catch (err) {
        if ((err as Error).name === "AbortError") return;
        setLoadError(err instanceof Error ? err.message : "加载音视频失败");
      } finally {
        if (!ctrl.signal.aborted) setLoadingBlob(false);
      }
    };

    void run();
    return () => {
      ctrl.abort();
      if (createdUrl) URL.revokeObjectURL(createdUrl);
    };
  }, [file.download_url]);

  const bumpFullscreenHud = useCallback(() => {
    setShowFullscreenHud(true);
    if (hideHudTimerRef.current !== null) {
      window.clearTimeout(hideHudTimerRef.current);
    }
    hideHudTimerRef.current = window.setTimeout(() => {
      setShowFullscreenHud(false);
    }, 3000);
  }, []);

  useEffect(() => {
    const onFsChange = () => {
      const active = document.fullscreenElement === videoFrameRef.current;
      setIsFullscreen(active);
      if (active) {
        bumpFullscreenHud();
      } else if (hideHudTimerRef.current !== null) {
        window.clearTimeout(hideHudTimerRef.current);
        hideHudTimerRef.current = null;
      }
    };
    document.addEventListener("fullscreenchange", onFsChange);
    return () => {
      document.removeEventListener("fullscreenchange", onFsChange);
      if (hideHudTimerRef.current !== null) {
        window.clearTimeout(hideHudTimerRef.current);
      }
    };
  }, [bumpFullscreenHud]);

  const togglePlay = useCallback(async () => {
    const el = mediaRef.current;
    if (!el || !blobUrl) return;
    if (el.paused) {
      try {
        await el.play();
      } catch {
        // 忽略播放被中断
      }
    } else {
      el.pause();
    }
  }, [blobUrl]);

  const seekBy = useCallback((deltaSeconds: number) => {
    const el = mediaRef.current;
    if (!el) return;
    const max = Number.isFinite(el.duration) ? el.duration : duration;
    const next = Math.min(max || 0, Math.max(0, el.currentTime + deltaSeconds));
    el.currentTime = next;
    setCurrentTime(next);
  }, [duration]);

  const seekTo = useCallback((nextSeconds: number) => {
    const el = mediaRef.current;
    if (!el) return;
    el.currentTime = nextSeconds;
    setCurrentTime(nextSeconds);
  }, []);

  const toggleMute = useCallback(() => {
    const el = mediaRef.current;
    if (!el) return;
    const nextMuted = !el.muted;
    el.muted = nextMuted;
    setMuted(nextMuted);
  }, []);

  const changeVolume = useCallback((nextVol: number) => {
    const el = mediaRef.current;
    const clamped = Math.min(1, Math.max(0, nextVol));
    if (el) {
      el.volume = clamped;
      el.muted = clamped === 0;
    }
    setVolume(clamped);
    setMuted(clamped === 0);
  }, []);

  const changeRate = useCallback((nextRate: number) => {
    const el = mediaRef.current;
    if (el) el.playbackRate = nextRate;
    setPlaybackRate(nextRate);
  }, []);

  const toggleLoop = useCallback(() => {
    const el = mediaRef.current;
    const nextLoop = !loop;
    if (el) el.loop = nextLoop;
    setLoop(nextLoop);
  }, [loop]);

  const togglePiP = useCallback(async () => {
    const el = mediaRef.current;
    if (!(el instanceof HTMLVideoElement) || !document.pictureInPictureEnabled) return;
    try {
      if (document.pictureInPictureElement === el) {
        await document.exitPictureInPicture();
      } else {
        await el.requestPictureInPicture();
      }
    } catch {
      // 忽略画中画状态切换失败
    }
  }, []);

  const toggleFullscreen = useCallback(async () => {
    if (isAudio) return;
    const frame = videoFrameRef.current;
    if (!frame) return;
    try {
      if (document.fullscreenElement === frame) {
        await document.exitFullscreen();
      } else if (frame.requestFullscreen) {
        await frame.requestFullscreen();
      }
    } catch {
      // 忽略权限策略限制
    }
  }, [isAudio]);

  // 键盘快捷键
  useEffect(() => {
    if (!blobUrl) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.altKey || event.ctrlKey || event.metaKey) return;
      if (isInteractiveShortcutSkipTarget(event.target)) return;

      switch (event.key) {
        case " ":
        case "k":
        case "K":
          event.preventDefault();
          void togglePlay();
          break;
        case "ArrowLeft":
          event.preventDefault();
          seekBy(event.shiftKey ? -15 : -5);
          break;
        case "ArrowRight":
          event.preventDefault();
          seekBy(event.shiftKey ? 15 : 5);
          break;
        case "ArrowUp":
          event.preventDefault();
          changeVolume((muted ? 0 : volume) + 0.1);
          break;
        case "ArrowDown":
          event.preventDefault();
          changeVolume((muted ? 0 : volume) - 0.1);
          break;
        case "m":
        case "M":
          event.preventDefault();
          toggleMute();
          break;
        case "f":
        case "F":
          if (!isAudio) {
            event.preventDefault();
            void toggleFullscreen();
          }
          break;
        default:
          break;
      }
    };

    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [blobUrl, changeVolume, isAudio, muted, seekBy, toggleFullscreen, toggleMute, togglePlay, volume]);

  const handleMediaProgress = (event: SyntheticEvent<HTMLMediaElement>) => {
    const el = event.currentTarget;
    if (!el.buffered || el.buffered.length === 0 || !el.duration) return;
    const end = el.buffered.end(el.buffered.length - 1);
    setBufferedPct(Math.min(100, Math.max(0, (end / el.duration) * 100)));
  };

  if (loadError) {
    return <PreviewStatus kind="error" message={loadError} onDownload={onDownload} />;
  }

  const progressPct = duration > 0 ? Math.min(100, Math.max(0, (currentTime / duration) * 100)) : 0;
  const effectiveVolumePct = (muted ? 0 : volume) * 100;

  const progressTrack = (
    <div className="relative flex h-4 w-full items-center">
      <div className="pointer-events-none absolute inset-x-0 h-1 overflow-hidden rounded-full bg-border/80">
        <div
          className="h-full bg-muted-foreground/25 transition-[width] duration-150"
          style={{ width: `${bufferedPct}%` }}
        />
      </div>
      <input
        type="range"
        min={0}
        max={duration || 0}
        step={0.1}
        value={Math.min(currentTime, duration || 0)}
        disabled={!ready}
        onChange={(e) => seekTo(Number(e.target.value))}
        style={{ "--progress": `${progressPct}%` } as CSSProperties}
        aria-label="播放进度"
        aria-valuetext={`${formatMediaTime(currentTime)} / ${formatMediaTime(duration)}`}
        className="media-range relative z-10 w-full"
      />
    </div>
  );

  const controlsToolbar = (overlayDark = false) => (
    <div
      ref={overlayDark ? undefined : toolbarRef}
      role="toolbar"
      aria-label="播放控制"
      {...TOOLBAR_FOCUSGROUP_ATTRS}
      className="flex flex-wrap items-center justify-between gap-2"
    >
      <div role="group" aria-label="播放与跳转" className="flex items-center gap-1">
        <Button
          type="button"
          size="icon"
          variant={playing ? "ghost" : "default"}
          aria-label={playing ? "暂停" : "播放"}
          title={playing ? "暂停 (Space)" : "播放 (Space)"}
          aria-disabled={!ready}
          onClick={() => {
            if (ready) void togglePlay();
          }}
          className={cn(
            "size-8 rounded-lg transition-[transform,background-color] duration-150 active:scale-[0.97]",
            !playing && "bg-primary text-primary-foreground hover:bg-primary/90",
            playing && (overlayDark ? "text-white hover:bg-white/15" : "text-foreground hover:bg-muted"),
          )}
        >
          {playing ? (
            <Pause className="size-4 fill-current" aria-hidden="true" />
          ) : (
            <Play className="size-4 fill-current" aria-hidden="true" />
          )}
        </Button>

        <Button
          type="button"
          size="icon"
          variant="ghost"
          aria-label="后退 10 秒"
          title="后退 10 秒 (←)"
          aria-disabled={!ready}
          onClick={() => {
            if (ready) seekBy(-10);
          }}
          className={cn(
            "size-8",
            overlayDark ? "text-white/85 hover:bg-white/15 hover:text-white" : "text-muted-foreground hover:text-foreground",
          )}
        >
          <RotateCcw className="size-3.5" aria-hidden="true" />
        </Button>

        <Button
          type="button"
          size="icon"
          variant="ghost"
          aria-label="前进 10 秒"
          title="前进 10 秒 (→)"
          aria-disabled={!ready}
          onClick={() => {
            if (ready) seekBy(10);
          }}
          className={cn(
            "size-8",
            overlayDark ? "text-white/85 hover:bg-white/15 hover:text-white" : "text-muted-foreground hover:text-foreground",
          )}
        >
          <RotateCw className="size-3.5" aria-hidden="true" />
        </Button>

        <span
          className={cn(
            "ml-1 font-mono text-xs tabular-nums",
            overlayDark ? "text-white/85" : "text-muted-foreground",
          )}
        >
          {formatMediaTime(currentTime)} / {formatMediaTime(duration)}
        </span>
      </div>

      <span
        role="separator"
        aria-orientation="vertical"
        className={cn("hidden h-4 w-px sm:inline-block", overlayDark ? "bg-white/20" : "bg-border")}
      />

      <div role="group" aria-label="音频与视图设置" className="flex items-center gap-1">
        <Button
          type="button"
          size="icon"
          variant="ghost"
          aria-label={muted ? "取消静音" : "静音"}
          aria-pressed={muted}
          title="静音切换 (M)"
          onClick={toggleMute}
          className={cn(
            "size-8",
            overlayDark ? "text-white/85 hover:bg-white/15 hover:text-white" : "text-muted-foreground hover:text-foreground",
            muted && !overlayDark && "text-accent",
          )}
        >
          {muted || volume === 0 ? (
            <VolumeX className="size-4" aria-hidden="true" />
          ) : (
            <Volume2 className="size-4" aria-hidden="true" />
          )}
        </Button>

        <input
          type="range"
          min={0}
          max={1}
          step={0.05}
          value={muted ? 0 : volume}
          onChange={(e) => changeVolume(Number(e.target.value))}
          style={{ "--progress": `${effectiveVolumePct}%` } as CSSProperties}
          aria-label="音量"
          className="media-range mr-1 hidden w-20 sm:block"
        />

        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <Button
              type="button"
              size="sm"
              variant="ghost"
              aria-label="播放倍速"
              title="播放倍速"
              className={cn(
                "h-8 min-w-[3rem] px-2 font-mono text-xs tabular-nums",
                overlayDark ? "text-white/90 hover:bg-white/15" : "text-muted-foreground hover:text-foreground",
              )}
            >
              {playbackRate}×
            </Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align="end" className="min-w-28">
            <DropdownMenuRadioGroup
              value={String(playbackRate)}
              onValueChange={(val) => changeRate(Number(val))}
            >
              {PLAYBACK_RATES.map((rate) => (
                <DropdownMenuRadioItem
                  key={rate}
                  value={String(rate)}
                  className="justify-between font-mono tabular-nums"
                >
                  <span>{rate}×</span>
                  {playbackRate === rate && <Check className="size-3.5 text-accent" aria-hidden="true" />}
                </DropdownMenuRadioItem>
              ))}
            </DropdownMenuRadioGroup>
          </DropdownMenuContent>
        </DropdownMenu>

        <Button
          type="button"
          size="icon"
          variant="ghost"
          aria-label="循环播放"
          aria-pressed={loop}
          title="循环播放"
          onClick={toggleLoop}
          className={cn(
            "size-8",
            overlayDark
              ? loop
                ? "bg-white/20 text-white"
                : "text-white/80 hover:bg-white/15 hover:text-white"
              : loop
                ? "bg-accent-soft text-accent hover:bg-accent-soft"
                : "text-muted-foreground hover:text-foreground",
          )}
        >
          <Repeat className="size-3.5" aria-hidden="true" />
        </Button>

        {pipSupported && (
          <Button
            type="button"
            size="icon"
            variant="ghost"
            aria-label="画中画"
            title="画中画"
            onClick={() => void togglePiP()}
            className={cn(
              "size-8",
              overlayDark ? "text-white/85 hover:bg-white/15 hover:text-white" : "text-muted-foreground hover:text-foreground",
            )}
          >
            <PictureInPicture2 className="size-4" aria-hidden="true" />
          </Button>
        )}

        {!isAudio && (
          <Button
            type="button"
            size="icon"
            variant="ghost"
            aria-label={isFullscreen ? "退出全屏" : "全屏播放"}
            title={isFullscreen ? "退出全屏 (F)" : "全屏播放 (F)"}
            onClick={() => void toggleFullscreen()}
            className={cn(
              "size-8",
              overlayDark ? "text-white/85 hover:bg-white/15 hover:text-white" : "text-muted-foreground hover:text-foreground",
            )}
          >
            {isFullscreen ? (
              <Minimize className="size-4" aria-hidden="true" />
            ) : (
              <Maximize className="size-4" aria-hidden="true" />
            )}
          </Button>
        )}
      </div>
    </div>
  );

  // 音频工作台卡片模式
  if (isAudio) {
    return (
      <div className="flex h-full w-full items-center justify-center bg-sidebar p-4 sm:p-6">
        <div className="w-full max-w-lg rounded-2xl border border-border bg-card p-6 shadow-sm">
          <div className="flex items-center gap-3.5">
            <div className="flex size-12 shrink-0 items-center justify-center rounded-xl border border-border/70 bg-sidebar">
              <FileIcon filename={file.name} className="size-6" />
            </div>
            <div className="min-w-0 flex-1">
              <h3 className="truncate text-sm font-semibold text-foreground">{file.name}</h3>
              <p className="mt-1 font-mono text-xs tabular-nums text-muted-foreground">
                {fileFormatLabel(file.name)} · {formatBytes(file.size)}
              </p>
            </div>
            <div
              aria-hidden="true"
              className="flex h-5 items-end gap-0.5 px-1"
            >
              {[0.55, 0.9, 0.65, 0.8].map((h, idx) => (
                <span
                  key={idx}
                  data-playing={playing ? "true" : "false"}
                  className="media-eq-bar w-1 rounded-full bg-accent/85"
                  style={{ height: `${Math.round(h * 100)}%`, animationDelay: `${idx * 120}ms` }}
                />
              ))}
            </div>
          </div>

          {blobUrl && (
            <audio
              ref={(node) => {
                mediaRef.current = node;
              }}
              src={blobUrl}
              preload="auto"
              onLoadedMetadata={(e) => {
                setDuration(e.currentTarget.duration || 0);
                setReady(true);
              }}
              onTimeUpdate={(e) => setCurrentTime(e.currentTarget.currentTime)}
              onProgress={handleMediaProgress}
              onPlay={() => setPlaying(true)}
              onPause={() => setPlaying(false)}
              onEnded={() => setPlaying(false)}
              onError={onCodecUnsupported}
              className="hidden"
            />
          )}

          <div className="mt-5 space-y-2.5">
            {loadingBlob ? (
              <div className="h-4 w-full animate-pulse rounded-full bg-muted" />
            ) : (
              progressTrack
            )}
            {controlsToolbar(false)}
          </div>
        </div>
      </div>
    );
  }

  // 视频双区影院模式
  return (
    <div className="flex h-full w-full flex-col overflow-hidden bg-sidebar">
      <div className="flex min-h-0 flex-1 items-center justify-center p-3 sm:p-5">
        {loadingBlob ? (
          <div className="flex w-full max-w-[800px] flex-col items-center gap-3">
            <div className="aspect-video w-full animate-pulse rounded-xl border border-border/60 bg-card/85 shadow-sm" />
            <span className="text-xs text-muted-foreground">正在加载视频…</span>
          </div>
        ) : (
          <div
            ref={videoFrameRef}
            onMouseMove={isFullscreen ? bumpFullscreenHud : undefined}
            className={cn(
              "relative flex max-h-full max-w-full items-center justify-center overflow-hidden bg-[#0B0C0E]",
              isFullscreen
                ? "h-full w-full rounded-none"
                : "rounded-xl shadow-[0_14px_40px_-12px_rgba(0,0,0,0.35)] ring-1 ring-black/10 dark:ring-white/10",
            )}
          >
            {blobUrl && (
              <video
                ref={(node) => {
                  mediaRef.current = node;
                }}
                src={blobUrl}
                preload="auto"
                playsInline
                onClick={() => void togglePlay()}
                onDoubleClick={() => void toggleFullscreen()}
                onLoadedMetadata={(e) => {
                  setDuration(e.currentTarget.duration || 0);
                  setReady(true);
                }}
                onTimeUpdate={(e) => setCurrentTime(e.currentTarget.currentTime)}
                onProgress={handleMediaProgress}
                onPlay={() => setPlaying(true)}
                onPause={() => setPlaying(false)}
                onEnded={() => setPlaying(false)}
                onError={onCodecUnsupported}
                className="block max-h-full max-w-full cursor-pointer object-contain"
              />
            )}

            {ready && !playing && (
              <button
                type="button"
                aria-label="播放视频"
                onClick={() => void togglePlay()}
                className="absolute flex size-14 items-center justify-center rounded-full bg-black/55 text-white ring-1 ring-white/25 backdrop-blur-md transition-[transform,background-color] duration-150 hover:bg-primary/90 active:scale-95"
              >
                <Play className="ml-0.5 size-6 fill-current" aria-hidden="true" />
              </button>
            )}

            {/* 原生全屏态：自动隐藏暗色毛玻璃底部栏 */}
            {isFullscreen && (
              <div
                className={cn(
                  "absolute inset-x-4 bottom-4 z-20 rounded-2xl border border-white/15 bg-black/75 px-4 py-2.5 text-white shadow-2xl backdrop-blur-md transition-opacity duration-200",
                  showFullscreenHud || !playing
                    ? "opacity-100"
                    : "pointer-events-none opacity-0 focus-within:pointer-events-auto focus-within:opacity-100",
                )}
              >
                {progressTrack}
                <div className="mt-1">{controlsToolbar(true)}</div>
              </div>
            )}
          </div>
        )}
      </div>

      {!isFullscreen && (
        <div className="shrink-0 border-t border-border/70 bg-card/95 px-4 py-2.5">
          {progressTrack}
          <div className="mt-1.5">{controlsToolbar(false)}</div>
        </div>
      )}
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
