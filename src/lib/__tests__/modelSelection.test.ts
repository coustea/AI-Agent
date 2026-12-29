import { describe, expect, it } from "vitest";

import { pickRandomModel } from "@/hooks/useModelSelection";
import { availableReasoningEfforts } from "@/lib/thinking";
import type { ModelOption } from "@/types/api";

const models: ModelOption[] = [
  { id: "nvidia/a", provider: "nvidia", owned_by: "nvidia", vision: false, context_window: 1, max_output_tokens: 1, input_budget: 1, reasoning_modes: [] },
  { id: "spark/b", provider: "spark", owned_by: "spark", vision: false, context_window: 1, max_output_tokens: 1, input_budget: 1, reasoning_modes: [] },
  { id: "modelscope/c", provider: "modelscope", owned_by: "modelscope", vision: false, context_window: 1, max_output_tokens: 1, input_budget: 1, reasoning_modes: [] },
];

describe("pickRandomModel", () => {
  it("excludes the current model and maps random values across candidates", () => {
    expect(pickRandomModel(models, "nvidia/a", () => 0)?.id).toBe("spark/b");
    expect(pickRandomModel(models, "nvidia/a", () => 0.99)?.id).toBe("modelscope/c");
    expect(pickRandomModel(models, "spark/b", () => 0.99)?.id).toBe("modelscope/c");
  });

  it("returns null when there is no alternative model", () => {
    expect(pickRandomModel([models[0]], "nvidia/a")).toBeNull();
    expect(pickRandomModel([], "nvidia/a")).toBeNull();
  });

  it("clamps out-of-range random implementations to a valid candidate", () => {
    expect(pickRandomModel(models, "nvidia/a", () => 2)?.id).toBe("modelscope/c");
    expect(pickRandomModel(models, "nvidia/a", () => -1)?.id).toBe("spark/b");
  });

  it("maps declared reasoning modes to supported efforts and hides thinking when empty", () => {
    expect(availableReasoningEfforts(["low", "high", "max"])).toEqual(["low", "high", "max"]);
    expect(availableReasoningEfforts(["high"])).toEqual(["high"]);
    expect(availableReasoningEfforts([])).toEqual([]);
  });
});
