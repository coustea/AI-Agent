// useModelSelection.ts 基于 TanStack Query 管理模型目录与用户模型切换。
import { useEffect } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";

import { api } from "@/lib/api";
import { formatUserError } from "@/lib/errors";
import { availableReasoningEfforts } from "@/lib/thinking";
import { useChatStore } from "@/stores/chatStore";
import type { ModelCatalog, ModelOption } from "@/types/api";

const MODEL_CATALOG_KEY = ["models"] as const;

/** 从除当前模型之外的目录项中随机选择一个；没有其他可用模型时返回 null。 */
export function pickRandomModel(
  models: readonly ModelOption[],
  currentModel: string,
  random: () => number = Math.random,
): ModelOption | null {
  const candidates = models.filter((model) => model.id !== currentModel);
  if (candidates.length === 0) return null;
  const index = Math.min(
    candidates.length - 1,
    Math.max(0, Math.floor(random() * candidates.length)),
  );
  return candidates[index];
}

/** 读取后端配置模型目录并切换当前用户的默认回答模型。 */
export function useModelSelection() {
  const queryClient = useQueryClient();

  const { data, isLoading, error, refetch } = useQuery({
    queryKey: MODEL_CATALOG_KEY,
    queryFn: ({ signal }) => api.listModels(signal),
  });

  const models = data?.data ?? [];
  const currentModel = data?.current ?? "";
  const currentOption = models.find((m) => m.id === currentModel) ?? null;

  // 已选模型下架时保留原 current 并提示重选，不静默切回默认模型。
  useEffect(() => {
    if (currentModel && models.length > 0 && !currentOption) {
      toast.error("当前模型已不在可用目录中，请重新选择模型");
    }
  }, [currentModel, currentOption, models.length]);

  useEffect(() => {
    if (!currentOption?.reasoning_modes) return;
    const efforts = availableReasoningEfforts(currentOption.reasoning_modes);
    const state = useChatStore.getState();
    if (efforts.length === 0) {
      if (state.enableThinking) state.setEnableThinking(false);
      return;
    }
    if (!efforts.includes(state.reasoningEffort)) state.setReasoningEffort(efforts[0]);
  }, [currentOption]);

  const mutation = useMutation({
    mutationFn: (model: string) => api.selectModel(model),
    onSuccess(result, requestedModel) {
      queryClient.setQueryData<ModelCatalog>(MODEL_CATALOG_KEY, (prev) =>
        prev ? { ...prev, current: result.current } : prev,
      );
      const applied =
        models.find((m) => m.id === result.current) ??
        models.find((m) => m.id === requestedModel);
      if (applied) {
        toast.success(`已切换到 ${applied.owned_by} · ${applied.id}`);
      }
      const chatState = useChatStore.getState();
      const activeId = chatState.activeId;
      if (activeId) {
        const session = chatState.sessions[activeId];
        if (session && !session.activeRun && session.messages.length > 0) {
          void chatState.refreshContextUsage(activeId);
        }
      }
    },
    onError(err: unknown) {
      toast.error(formatUserError(err, "切换模型失败"));
    },
  });

  const selectModel = async (model: string) => {
    if (mutation.isPending || model === currentModel) return;
    if (!models.some((m) => m.id === model)) return;
    await mutation.mutateAsync(model).catch(() => undefined);
  };

  const switchRandomModel = async () => {
    if (mutation.isPending) return;
    const next = pickRandomModel(models, currentModel);
    if (next) await selectModel(next.id);
  };

  return {
    models,
    currentModel,
    currentOption,
    loading: isLoading,
    switching: mutation.isPending,
    error: error ? formatUserError(error, "模型目录加载失败") : null,
    reload: async () => {
      await refetch();
    },
    selectModel,
    switchRandomModel,
  };
}
