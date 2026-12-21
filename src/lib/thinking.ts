// thinking.ts 集中维护前端思考强度选项、初始值校验与显示名称。
// 后端不保存或提供思考默认参数，每轮请求都必须显式上传开关和强度。
import type { ReasoningEffort, ReasoningMode } from "@/types/api";

export const REASONING_EFFORTS: readonly ReasoningEffort[] = [
  "minimal",
  "low",
  "medium",
  "high",
  "xhigh",
  "max",
];

/** 前端没有本地记录时使用的初始强度；该值会随每次运行显式上传。 */
export const DEFAULT_REASONING_EFFORT: ReasoningEffort = "medium";

const REASONING_EFFORT_LABELS: Record<ReasoningEffort, string> = {
  minimal: "最低",
  low: "低",
  medium: "中",
  high: "高",
  xhigh: "很高",
  max: "最高",
};

/** 判断任意本地存储或回调值是否为受支持的思考强度。 */
export function isReasoningEffort(value: unknown): value is ReasoningEffort {
  return typeof value === "string" && (REASONING_EFFORTS as readonly string[]).includes(value);
}

/** 返回思考强度的中文展示名称。 */
export function reasoningEffortLabel(effort: ReasoningEffort): string {
  return REASONING_EFFORT_LABELS[effort];
}

/** 把界面思考开关与强度收敛为后端唯一接受的标准模式。 */
export function buildReasoning(
  enableThinking: boolean,
  reasoningEffort: ReasoningEffort,
): ReasoningMode {
  if (!enableThinking) return "off";
  if (reasoningEffort === "minimal") return "low";
  if (reasoningEffort === "xhigh") return "max";
  return reasoningEffort;
}
