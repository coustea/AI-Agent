import type { ModelOption } from "@/types/api";

/** 从除当前模型之外的目录项中随机选择一个；没有其他可用模型时返回 null。 */
export function pickRandomModel(
  models: readonly ModelOption[],
  currentModel: string,
  random: () => number = Math.random,
): ModelOption | null {
  const candidates = models.filter((model) => model.model !== currentModel);
  if (candidates.length === 0) return null;
  const index = Math.min(
    candidates.length - 1,
    Math.max(0, Math.floor(random() * candidates.length)),
  );
  return candidates[index];
}
