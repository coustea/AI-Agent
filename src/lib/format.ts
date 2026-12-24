/** 通用耗时与时间格式化工具（基于 date-fns，跨对话、画像、知识库、工作区复用）。 */
import { format, isValid, parseISO } from "date-fns";

export function formatElapsed(ms?: number): string {
  if (ms === undefined || ms < 0) return "";
  if (ms < 1000) return `${ms} ms`;
  return `${(ms / 1000).toFixed(1)} s`;
}

function parseDateSafe(iso: string): Date | null {
  if (!iso) return null;
  const d = parseISO(iso);
  return isValid(d) ? d : null;
}

/** 计算进行中条目的实时耗时；非活动或未提供起点时返回已记录的耗时。 */
export function resolveLiveElapsedMs(
  active: boolean,
  now: number | null,
  startedAt: number | undefined,
  elapsedMs?: number,
): number | undefined {
  if (active && now !== null && startedAt !== undefined) {
    return Math.max(elapsedMs ?? 0, now - startedAt);
  }
  return elapsedMs;
}

export function formatShortDateTime(iso: string): string {
  const d = parseDateSafe(iso);
  return d ? format(d, "MM/dd HH:mm") : "";
}

export function formatShortTime(iso: string): string {
  const d = parseDateSafe(iso);
  return d ? format(d, "HH:mm") : "";
}
