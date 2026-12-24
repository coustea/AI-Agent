import { describe, expect, it } from "vitest";

import { pickRandomModel } from "@/hooks/useModelSelection";
import type { ModelOption } from "@/types/api";

const models: ModelOption[] = [
  { id: "nvidia/a", owned_by: "nvidia", inputs: ["text"], supports_tools: true, context_window: 1, max_output_tokens: 1, input_budget: 1 },
  { id: "spark/b", owned_by: "spark", inputs: ["text"], supports_tools: true, context_window: 1, max_output_tokens: 1, input_budget: 1 },
  { id: "modelscope/c", owned_by: "modelscope", inputs: ["text"], supports_tools: true, context_window: 1, max_output_tokens: 1, input_budget: 1 },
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
});
