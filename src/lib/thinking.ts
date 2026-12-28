// thinking.ts 集中维护前端唯一规范的思考开关、档位选项、持久化校验与显示名称。
// 思考模式由前端每轮显式上传；支持低/高/最高档和 off。
import type { ReasoningEffort, ReasoningMode } from "@/types/api";

/** 可选的规范启用档位；默认使用 high，不保留旧别名或过渡映射。 */
export const REASONING_EFFORTS: readonly ReasoningEffort[] = ["low", "high", "max"];

const MODE_GROUPS: Record<ReasoningEffort, readonly string[]> = {
  low: ["minimal", "low", "medium"],
  high: ["high"],
  max: ["xhigh"],
};

/** 按模型目录给出的实际档位过滤界面可选项；未提供目录字段时保留全部。 */
export function availableReasoningEfforts(modes?: readonly string[]): ReasoningEffort[] {
  if (!Array.isArray(modes)) return [...REASONING_EFFORTS];
  const available = REASONING_EFFORTS.filter((effort) =>
    modes.some((mode) => MODE_GROUPS[effort].includes(mode)),
  );
  return available.length > 0 ? available : [];
}

/** 新会话或本地持久化值无效时使用的规范档位。 */
export const DEFAULT_REASONING_EFFORT: ReasoningEffort = "high";

const REASONING_EFFORT_LABELS: Record<ReasoningEffort, string> = {
  low: "低",
  high: "高",
  max: "最高",
};

/** 判断任意本地存储或回调值是否为当前支持的规范档位。 */
export function isReasoningEffort(value: unknown): value is ReasoningEffort {
  return typeof value === "string" && (REASONING_EFFORTS as readonly string[]).includes(value);
}

/** 返回思考档位的中文展示名称。 */
export function reasoningEffortLabel(effort: ReasoningEffort): string {
  return REASONING_EFFORT_LABELS[effort];
}

/** 根据界面开关与档位生成协议唯一接受的 reasoning 模式，关闭时始终发送 off。 */
export function buildReasoning(
  enableThinking: boolean,
  reasoningEffort: ReasoningEffort,
): ReasoningMode {
  return enableThinking ? reasoningEffort : "off";
}
