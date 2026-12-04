import { useEffect, useRef, type RefObject } from "react";

export const TOOLBAR_FOCUSGROUP_ATTRS = {
  focusgroup: "toolbar wrap",
} as Record<string, string>;

function visibleToolbarButtons(container: HTMLElement): HTMLButtonElement[] {
  return Array.from(container.querySelectorAll<HTMLButtonElement>("button")).filter(
    (btn) => !btn.hidden && btn.getAttribute("aria-hidden") !== "true" && btn.offsetParent !== null,
  );
}

/**
 * 为 role="toolbar" 提供单一 Tab 停靠点与方向键导航回退：
 * 优先依赖原生 focusgroup="toolbar wrap"，仅在不支持的浏览器安装 roving tabindex。
 */
export function useToolbarFocus<T extends HTMLElement = HTMLDivElement>(): RefObject<T | null> {
  const ref = useRef<T | null>(null);

  useEffect(() => {
    const bar = ref.current;
    if (!bar || "focusGroup" in HTMLElement.prototype) return;

    const syncTabIndices = (active?: HTMLButtonElement | null): HTMLButtonElement[] => {
      const items = visibleToolbarButtons(bar);
      if (items.length === 0) return items;
      const current = active && items.includes(active)
        ? active
        : items.find((item) => item.tabIndex === 0) ?? items[0]!;
      items.forEach((btn) => {
        btn.tabIndex = btn === current ? 0 : -1;
      });
      return items;
    };

    syncTabIndices();

    const observer = new MutationObserver(() => {
      syncTabIndices(document.activeElement instanceof HTMLButtonElement ? document.activeElement : null);
    });
    observer.observe(bar, { childList: true, subtree: true, attributes: true, attributeFilter: ["hidden"] });

    const onFocusIn = (event: FocusEvent) => {
      if (!(event.target instanceof HTMLButtonElement)) return;
      const items = visibleToolbarButtons(bar);
      if (!items.includes(event.target)) return;
      items.forEach((btn) => {
        btn.tabIndex = btn === event.target ? 0 : -1;
      });
    };

    const onKeyDown = (event: KeyboardEvent) => {
      if (event.altKey || event.ctrlKey || event.metaKey) return;
      const items = visibleToolbarButtons(bar);
      if (items.length === 0) return;

      const rtl = getComputedStyle(bar).direction === "rtl";
      const vertical = bar.getAttribute("aria-orientation") === "vertical";
      const steps: Record<string, number> = vertical
        ? { ArrowDown: 1, ArrowUp: -1 }
        : { ArrowRight: rtl ? -1 : 1, ArrowLeft: rtl ? 1 : -1 };

      let nextIndex = -1;
      const currentIndex = document.activeElement instanceof HTMLButtonElement
        ? items.indexOf(document.activeElement)
        : -1;

      if (event.key === "Home") {
        nextIndex = 0;
      } else if (event.key === "End") {
        nextIndex = items.length - 1;
      } else if (event.key in steps) {
        const delta = steps[event.key]!;
        const base = currentIndex >= 0 ? currentIndex : 0;
        nextIndex = (base + delta + items.length) % items.length;
      }

      if (nextIndex < 0) return;
      event.preventDefault();
      const target = items[nextIndex]!;
      items.forEach((btn) => {
        btn.tabIndex = btn === target ? 0 : -1;
      });
      target.focus();
    };

    bar.addEventListener("focusin", onFocusIn);
    bar.addEventListener("keydown", onKeyDown);
    return () => {
      observer.disconnect();
      bar.removeEventListener("focusin", onFocusIn);
      bar.removeEventListener("keydown", onKeyDown);
    };
  }, []);

  return ref;
}
