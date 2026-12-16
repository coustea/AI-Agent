import { useEffect, useId, useMemo, useRef, useState } from "react";
import { AlertTriangle } from "lucide-react";

import { useDocumentDarkMode } from "@/hooks/useTheme";
import {
  buildHtmlDiagramDocument,
  clampDiagramHeight,
  DEFAULT_DIAGRAM_HEIGHT,
  HTML_DIAGRAM_MSG_ERROR,
  HTML_DIAGRAM_MSG_RESIZE,
  HTML_DIAGRAM_MSG_THEME,
} from "@/lib/htmlDiagram";
import { cn } from "@/lib/utils";

interface HtmlSandboxFrameProps {
  code: string;
  title: string;
  /** 内联聊天图解默认启用零外联严格 CSP；工作区 /output/*.html 可传 false 兼容外部脚本产物。 */
  strictCsp?: boolean;
  /** true 时根据内容 ResizeObserver 自动撑高（聊天内联）；false 时占满父容器高度（全屏/工作区预览）。 */
  autoHeight?: boolean;
  onSwitchToCode?: () => void;
}

/**
 * 全局共享的隔离 HTML 沙箱帧组件：
 * - 严格 sandbox="allow-scripts"（无 allow-same-origin，完全隔离 JWT/DOM）
 * - 自动同步亮/暗主题（不重载 iframe，不丢失交互状态）
 * - 支持内容自适应高度与脚本运行时错误捕获
 */
export function HtmlSandboxFrame({
  code,
  title,
  strictCsp = true,
  autoHeight = true,
  onSwitchToCode,
}: HtmlSandboxFrameProps) {
  const isDark = useDocumentDarkMode();
  const instanceId = useId();
  const iframeRef = useRef<HTMLIFrameElement>(null);
  const latestDarkRef = useRef(isDark);
  latestDarkRef.current = isDark;

  const [height, setHeight] = useState(DEFAULT_DIAGRAM_HEIGHT);
  const [runtimeError, setRuntimeError] = useState<string | null>(null);

  // 仅当源码或沙箱模式变化时重建 srcDoc，避免亮/暗主题切换重置交互状态。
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

  useEffect(() => {
    setRuntimeError(null);
    if (autoHeight) setHeight(DEFAULT_DIAGRAM_HEIGHT);
  }, [srcDoc, autoHeight]);

  const syncThemeToFrame = (dark: boolean) => {
    iframeRef.current?.contentWindow?.postMessage(
      { type: HTML_DIAGRAM_MSG_THEME, theme: dark ? "dark" : "light" },
      "*",
    );
  };

  useEffect(() => {
    syncThemeToFrame(isDark);
  }, [isDark]);

  useEffect(() => {
    if (typeof window === "undefined") return;
    const handleMessage = (event: MessageEvent) => {
      const frameWindow = iframeRef.current?.contentWindow;
      if (!frameWindow || event.source !== frameWindow) return;
      const data = event.data as Record<string, unknown> | null;
      if (!data || data.id !== instanceId) return;

      if (data.type === HTML_DIAGRAM_MSG_RESIZE && autoHeight) {
        const next = clampDiagramHeight(data.height);
        if (next !== null) setHeight(next);
      } else if (data.type === HTML_DIAGRAM_MSG_ERROR && typeof data.message === "string") {
        setRuntimeError(data.message);
      }
    };

    window.addEventListener("message", handleMessage);
    return () => window.removeEventListener("message", handleMessage);
  }, [instanceId, autoHeight]);

  return (
    <div className={cn("relative flex w-full flex-col", !autoHeight && "h-full min-h-0")}>
      <iframe
        ref={iframeRef}
        srcDoc={srcDoc}
        title={title}
        sandbox="allow-scripts"
        referrerPolicy="no-referrer"
        onLoad={() => syncThemeToFrame(latestDarkRef.current)}
        style={autoHeight ? { height: `${height}px` } : undefined}
        className={cn(
          "block w-full border-0 bg-transparent transition-[height] duration-150",
          autoHeight ? "min-h-[120px]" : "min-h-0 flex-1 h-full",
        )}
      />

      {runtimeError && (
        <div
          role="alert"
          className="flex items-center justify-between gap-2 border-t border-destructive/30 bg-destructive-subtle px-3 py-1.5 text-[11.5px] text-destructive"
        >
          <span className="flex min-w-0 items-center gap-1.5">
            <AlertTriangle className="size-3.5 shrink-0" aria-hidden="true" />
            <span className="truncate">交互脚本运行提示：{runtimeError}</span>
          </span>
          {onSwitchToCode && (
            <button
              type="button"
              onClick={onSwitchToCode}
              className="shrink-0 rounded-md px-2 py-0.5 text-[11px] font-medium underline-offset-2 hover:underline"
            >
              查看代码
            </button>
          )}
        </div>
      )}
    </div>
  );
}
