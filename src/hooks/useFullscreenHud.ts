import { useCallback, useEffect, useRef, useState, type RefObject } from "react";

/** 统一管理全屏状态、切换操作以及全屏下 3 秒自动隐藏 HUD 的计时器逻辑。 */
export function useFullscreenHud(
  targetRef: RefObject<HTMLElement | null>,
  enabled = true,
  hideDelayMs = 3000,
) {
  const hideTimerRef = useRef<number | null>(null);
  const [isFullscreen, setIsFullscreen] = useState(false);
  const [showFullscreenHud, setShowFullscreenHud] = useState(true);

  const bumpFullscreenHud = useCallback(() => {
    setShowFullscreenHud(true);
    if (hideTimerRef.current !== null) {
      window.clearTimeout(hideTimerRef.current);
    }
    hideTimerRef.current = window.setTimeout(() => {
      setShowFullscreenHud(false);
    }, hideDelayMs);
  }, [hideDelayMs]);

  useEffect(() => {
    const onFullscreenChange = () => {
      const active = document.fullscreenElement === targetRef.current;
      setIsFullscreen(active);
      if (active) {
        bumpFullscreenHud();
      } else if (hideTimerRef.current !== null) {
        window.clearTimeout(hideTimerRef.current);
        hideTimerRef.current = null;
      }
    };
    document.addEventListener("fullscreenchange", onFullscreenChange);
    return () => {
      document.removeEventListener("fullscreenchange", onFullscreenChange);
      if (hideTimerRef.current !== null) {
        window.clearTimeout(hideTimerRef.current);
      }
    };
  }, [bumpFullscreenHud, targetRef]);

  const toggleFullscreen = useCallback(async () => {
    if (!enabled) return;
    const el = targetRef.current;
    if (!el) return;
    try {
      if (document.fullscreenElement === el) {
        await document.exitFullscreen();
      } else if (el.requestFullscreen) {
        await el.requestFullscreen();
      }
    } catch {
      // 忽略浏览器权限策略限制导致的 requestFullscreen 拒绝
    }
  }, [enabled, targetRef]);

  return { isFullscreen, showFullscreenHud, bumpFullscreenHud, toggleFullscreen };
}
