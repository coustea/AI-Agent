import { useCallback, useEffect, useRef, useState } from "react";
import { toast } from "sonner";

import { api } from "@/lib/api";
import { pickRandomModel } from "@/lib/modelSelection";
import type { ModelOption } from "@/types/api";

/** 当前 ModelGate 可用模型目录与随机切换操作。 */
export interface ModelSelection {
  models: ModelOption[];
  currentModel: string;
  currentOption: ModelOption | null;
  loading: boolean;
  switching: boolean;
  error: string | null;
  reload: () => Promise<void>;
  switchRandomModel: () => Promise<void>;
}

/**
 * 读取 ModelGate 模型目录并切换当前进程模型。
 * 选择结果由后端 `/api/v1/models/select` 持有；本 hook 只缓存展示状态，
 * 成功切换时通过 onModelApplied 通知上层同步 Context 窗口。
 */
export function useModelSelection(
  onModelApplied?: (model: ModelOption) => void,
): ModelSelection {
  const [models, setModels] = useState<ModelOption[]>([]);
  const [currentModel, setCurrentModel] = useState("");
  const [loading, setLoading] = useState(true);
  const [switching, setSwitching] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const switchingRef = useRef(false);
  const onModelAppliedRef = useRef(onModelApplied);
  onModelAppliedRef.current = onModelApplied;

  const applyOption = useCallback((option: ModelOption | undefined) => {
    if (option) onModelAppliedRef.current?.(option);
  }, []);

  const load = useCallback(async (signal?: AbortSignal) => {
    setLoading(true);
    setError(null);
    try {
      const catalog = await api.listModels(signal);
      if (signal?.aborted) return;
      const nextModels = catalog.models ?? [];
      setModels(nextModels);
      setCurrentModel(catalog.current);
      applyOption(nextModels.find((model) => model.model === catalog.current));
    } catch (err) {
      if (signal?.aborted) return;
      setError(err instanceof Error ? err.message : "模型目录加载失败");
    } finally {
      if (!signal?.aborted) setLoading(false);
    }
  }, [applyOption]);

  useEffect(() => {
    const controller = new AbortController();
    void load(controller.signal);
    return () => controller.abort();
  }, [load]);

  const reload = useCallback(async () => {
    await load();
  }, [load]);

  const switchRandomModel = useCallback(async () => {
    if (switchingRef.current) return;
    const next = pickRandomModel(models, currentModel);
    if (!next) return;
    switchingRef.current = true;
    setSwitching(true);
    try {
      const result = await api.selectModel(next.model);
      setCurrentModel(result.current);
      const applied = models.find((model) => model.model === result.current) ?? next;
      applyOption(applied);
      toast.success(`已切换到 ${applied.provider} · ${applied.model}`);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "切换模型失败");
    } finally {
      switchingRef.current = false;
      setSwitching(false);
    }
  }, [applyOption, currentModel, models]);

  const currentOption = models.find((model) => model.model === currentModel) ?? null;

  return {
    models,
    currentModel,
    currentOption,
    loading,
    switching,
    error,
    reload,
    switchRandomModel,
  };
}
