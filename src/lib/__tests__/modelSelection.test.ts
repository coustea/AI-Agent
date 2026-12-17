import { describe, expect, it } from "vitest";

import { pickRandomModel } from "@/lib/modelSelection";
import type { ModelOption } from "@/types/api";

const models: ModelOption[] = [
  { model: "nvidia/a", provider: "nvidia", context_window: 100, max_output_tokens: 10, input_budget: 80, supports_vision: true, supports_tools: true, supports_thinking: true },
  { model: "spark/b", provider: "spark", context_window: 200, max_output_tokens: 20, input_budget: 160, supports_vision: false, supports_tools: true, supports_thinking: false },
  { model: "modelscope/c", provider: "modelscope", context_window: 300, max_output_tokens: 30, input_budget: 250, supports_vision: true, supports_tools: true, supports_thinking: true },
];

describe("pickRandomModel", () => {
  it("excludes the current model and maps random values across candidates", () => {
    expect(pickRandomModel(models, "nvidia/a", () => 0)?.model).toBe("spark/b");
    expect(pickRandomModel(models, "nvidia/a", () => 0.99)?.model).toBe("modelscope/c");
    expect(pickRandomModel(models, "spark/b", () => 0.99)?.model).toBe("modelscope/c");
  });

  it("returns null when there is no alternative model", () => {
    expect(pickRandomModel([models[0]], "nvidia/a")).toBeNull();
    expect(pickRandomModel([], "nvidia/a")).toBeNull();
  });

  it("clamps out-of-range random implementations to a valid candidate", () => {
    expect(pickRandomModel(models, "nvidia/a", () => 2)?.model).toBe("modelscope/c");
    expect(pickRandomModel(models, "nvidia/a", () => -1)?.model).toBe("spark/b");
  });
});
