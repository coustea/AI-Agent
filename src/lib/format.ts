/** 通用数值、耗时与时间格式化工具（跨对话、画像、知识库、工作区复用）。 */

export function formatElapsed(ms?: number): string {
  if (ms === undefined || ms < 0) return "";
  if (ms < 1000) return `${ms} ms`;
  return `${(ms / 1000).toFixed(1)} s`;
}

const INT_FMT = new Intl.NumberFormat("zh-CN");
const SHORT_DATETIME_FMT = new Intl.DateTimeFormat("zh-CN", {
  month: "2-digit",
  day: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
});
const SHORT_TIME_FMT = new Intl.DateTimeFormat("zh-CN", {
  hour: "2-digit",
  minute: "2-digit",
});

export function formatInteger(value: number): string {
  return INT_FMT.format(value);
}

export function formatShortDateTime(iso: string): string {
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? "" : SHORT_DATETIME_FMT.format(d);
}

export function formatShortTime(iso: string): string {
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? "" : SHORT_TIME_FMT.format(d);
}
