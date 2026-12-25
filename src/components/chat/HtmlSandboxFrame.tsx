import { useCallback, useEffect, useId, useMemo, useRef, useState } from "react";
import { AlertTriangle, Maximize2, RotateCw } from "lucide-react";

import { Button } from "@/components/ui/button";
import { useTheme } from "@/hooks/useTheme";
import {
  buildHtmlDiagramDocument,
  clampDiagramHeight,
  DEFAULT_DIAGRAM_HEIGHT,
  HTML_DIAGRAM_MSG_ERROR,
  HTML_DIAGRAM_MSG_MEASURE,
  HTML_DIAGRAM_MSG_RESIZE,
  HTML_DIAGRAM_MSG_THEME,
  MAX_DIAGRAM_HEIGHT,
  type HtmlCanvasTheme,
} from "@/lib/htmlDiagram";
import { cn } from "@/lib/utils";

interface HtmlSandboxFrameProps {
  code: string;
  title: string;
  strictCsp?: boolean;
  autoHeight?: boolean;
  canvasTheme?: HtmlCanvasTheme;
  reloadKey?: number;
  onSwitchToCode?: () => void;
  onReload?: () => void;
  onExpand?: () => void;
}

/**
 * 全局共享的隔离 HTML 沙箱帧组件：
 * - 严格 sandbox="allow-scripts"（无 allow-same-origin，完全隔离 JWT/DOM）
 * - 支持亮/暗主题无刷新同步（含 themechange 事件）与独立画布主题覆盖
 * - 绘制完成即挂载可见 iframe，通过父级主动握手获取真实内容高度，避免离屏节流或首帧消息丢失导致图解被隐藏
 */
export function HtmlSandboxFrame({
  code,
  title,
  strictCsp = true,
  autoHeight = true,
  canvasTheme = "auto",
  reloadKey = 0,
  onSwitchToCode,
  onReload,
  onExpand,
}: HtmlSandboxFrameProps) {
  const { isDark: docDark } = useTheme();
  const effectiveDark = canvasTheme === "auto" ? docDark : canvasTheme === "dark";
  const instanceId = useId();
  const iframeRef = useRef<HTMLIFrameElement>(null);
  const latestDarkRef = useRef(effectiveDark);
  latestDarkRef.current = effectiveDark;

  const [height, setHeight] = useState(DEFAULT_DIAGRAM_HEIGHT);
  const [heightClamped, setHeightClamped] = useState(false);
  const [runtimeError, setRuntimeError] = useState<string | null>(null);

  const srcDoc = useMemo(
    () =>
      buildHtmlDiagramDocument(code, {
        id: instanceId,
        isDark: latestDarkRef.current,
        strictCsp,
        measureHeight: autoHeight,
      }),
    [code, instanceId, strictCsp, autoHeight],
  );

  const requestMeasure = useCallback(() => {
    if (!autoHeight) return;
    iframeRef.current?.contentWindow?.postMessage(
      { type: HTML_DIAGRAM_MSG_MEASURE, id: instanceId },
      "*",
    );
  }, [autoHeight, instanceId]);

  useEffect(() => {
    setRuntimeError(null);
    setHeightClamped(false);
    if (!autoHeight) return;
    setHeight(DEFAULT_DIAGRAM_HEIGHT);
  }, [srcDoc, autoHeight, reloadKey]);

  const syncThemeToFrame = (dark: boolean) => {
    iframeRef.current?.contentWindow?.postMessage(
      { type: HTML_DIAGRAM_MSG_THEME, theme: dark ? "dark" : "light" },
      "*",
    );
  };

  useEffect(() => {
    syncThemeToFrame(effectiveDark);
  }, [effectiveDark]);

  useEffect(() => {
    if (typeof window === "undefined" || !autoHeight) return;
    const handleMessage = (event: MessageEvent) => {
      const frameWindow = iframeRef.current?.contentWindow;
      if (!frameWindow || event.source !== frameWindow) return;
      const data = event.data as Record<string, unknown> | null;
      if (!data || data.id !== instanceId) return;

      if (data.type === HTML_DIAGRAM_MSG_RESIZE) {
        const raw = typeof data.height === "number" ? data.height : 0;
        const next = clampDiagramHeight(raw);
        if (next !== null) {
          setHeight(next);
          setHeightClamped(raw > MAX_DIAGRAM_HEIGHT);
        }
      } else if (data.type === HTML_DIAGRAM_MSG_ERROR && typeof data.message === "string") {
        setRuntimeError(data.message);
      }
    };

    window.addEventListener("message", handleMessage);
    // 监听建立后立即向已加载帧要一次高度，覆盖 iframe 先加载、首条 resize 早于监听到达的竞态。
    requestMeasure();
    return () => window.removeEventListener("message", handleMessage);
  }, [instanceId, autoHeight, requestMeasure]);

  return (
    <div
      className={cn(
        "relative flex w-full flex-col transition-colors duration-150",
        canvasTheme === "light"
          ? "bg-white text-[#141413]"
          : canvasTheme === "dark"
            ? "bg-[#30302E] text-[#FAF9F5]"
            : "bg-card",
        !autoHeight && "h-full min-h-0",
      )}
    >
      <iframe
        key={reloadKey}
        ref={iframeRef}
        srcDoc={srcDoc}
        title={title}
        sandbox="allow-scripts"
        referrerPolicy="no-referrer"
        onLoad={() => {
          syncThemeToFrame(latestDarkRef.current);
          // load 事件发生时桥接脚本必定已执行，主动回报高度可避开离屏 iframe 的 rAF 节流。
          requestMeasure();
        }}
        style={autoHeight ? { height: `${height}px` } : undefined}
        className={cn(
          "block w-full border-0 bg-transparent transition-[height] duration-[220ms] ease-[cubic-bezier(0.23,1,0.32,1)]",
          autoHeight ? "min-h-[120px]" : "h-full min-h-0 flex-1",
        )}
      />

      {autoHeight && heightClamped && onExpand && !runtimeError && (
        <div className="flex items-center justify-between gap-2 border-t border-border/60 bg-gradient-to-r from-sidebar/80 via-card to-sidebar/80 px-3.5 py-2 text-[11.5px] text-muted-foreground">
          <span>可视化内容较长，展开可获得完整交互视野</span>
          <Button
            type="button"
            variant="ghost"
            size="xs"
            onClick={onExpand}
            className="h-6 rounded-full bg-accent-soft/80 px-2.5 text-[11.5px] text-accent hover:bg-accent-soft hover:text-accent"
          >
            <Maximize2 className="size-3" aria-hidden="true" />
            <span>展开查看</span>
          </Button>
        </div>
      )}

      {runtimeError && (
        <div
          role="alert"
          className="flex flex-wrap items-center justify-between gap-2 border-t border-destructive/25 bg-destructive-subtle px-3.5 py-2 text-[11.5px] text-destructive"
        >
          <span className="flex min-w-0 flex-1 items-center gap-1.5">
            <AlertTriangle className="size-3.5 shrink-0" aria-hidden="true" />
            <span className="truncate">交互脚本运行异常，可尝试重试或查看源码</span>
          </span>
          <div className="flex shrink-0 items-center gap-1.5">
            {onReload && (
              <Button
                type="button"
                variant="outline"
                size="xs"
                onClick={onReload}
                className="h-6 border-destructive/25 px-2 text-[11px]"
              >
                <RotateCw className="size-3" aria-hidden="true" />
                <span>重试</span>
              </Button>
            )}
            {onSwitchToCode && (
              <Button
                type="button"
                variant="link"
                size="xs"
                onClick={onSwitchToCode}
                className="h-6 px-2 text-[11px] text-destructive"
              >
                查看代码
              </Button>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
