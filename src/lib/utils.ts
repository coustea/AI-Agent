import { type ClassValue, clsx } from "clsx";
import type { KeyboardEvent } from "react";
import { twMerge } from "tailwind-merge";

export function cn(...inputs: ClassValue[]) {
  return twMerge(clsx(inputs));
}

/** 轻量无状态工具栏方向键导航（ArrowLeft/Right/Home/End），全屏切换重挂载不失效。 */
export function handleToolbarArrowKeyDown(e: KeyboardEvent<HTMLElement>): void {
  if (e.key !== "ArrowRight" && e.key !== "ArrowLeft" && e.key !== "Home" && e.key !== "End") {
    return;
  }
  const container = e.currentTarget;
  const items = Array.from(
    container.querySelectorAll<HTMLElement>(
      'button:not([disabled]):not([tabindex="-1"]), a[href]:not([tabindex="-1"]), [role="tab"]:not([disabled])',
    ),
  ).filter((el) => el.offsetParent !== null);
  if (items.length <= 1) return;

  const active = document.activeElement as HTMLElement | null;
  const idx = active ? items.indexOf(active) : -1;
  if (idx < 0) return;

  e.preventDefault();
  const nextIdx =
    e.key === "ArrowRight"
      ? (idx + 1) % items.length
      : e.key === "ArrowLeft"
        ? (idx - 1 + items.length) % items.length
        : e.key === "Home"
          ? 0
          : items.length - 1;
  items[nextIdx]?.focus();
}

const EDITABLE_TARGET_SELECTOR =
  'input, textarea, select, [contenteditable="true"], [contenteditable=""]';

/** 判断快捷键事件目标是否位于表单控件或（可选）工具栏内，避免拦截正常交互。 */
export function isShortcutSkipTarget(
  target: EventTarget | null,
  options?: { skipToolbar?: boolean },
): boolean {
  if (!(target instanceof Element)) return false;
  const selector = options?.skipToolbar
    ? `${EDITABLE_TARGET_SELECTOR}, [role="toolbar"]`
    : EDITABLE_TARGET_SELECTOR;
  return Boolean(target.closest(selector));
}
