// api.test.ts 覆盖前后端模型目录、运行内容与注册默认 Key 的 HTTP 契约。
import { describe, expect, it, vi } from "vitest";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { api, parseErrorResponse } from "@/lib/api";
import { MessageList } from "@/components/chat/MessageList";
import { buildReasoning, DEFAULT_REASONING_EFFORT, REASONING_EFFORTS } from "@/lib/thinking";
import type { StartRunPayload } from "@/types/api";

describe("chat run content contract", () => {
  it.each<StartRunPayload>([
    { action: "send", content: [{ type: "image", attachment_id: "image-1" }], reasoning: "off" },
    { action: "send", content: [{ type: "text", text: "对比附件" }, { type: "file", attachment_id: "file-1" }, { type: "image", attachment_id: "image-1" }], reasoning: "high" },
    { action: "regenerate", reasoning: "off", turn_id: 1 },
  ])("submits the explicit action and ordered content: $action", async (payload) => {
    const run = { id: "r1", conversation_id: "c1", status: "queued" };
    const fetcher = vi.fn<typeof fetch>().mockResolvedValue(new Response(JSON.stringify({ code: 0, data: run })));
    vi.stubGlobal("fetch", fetcher);
    try {
      expect(await api.startRun("c1", payload)).toEqual(run);
      expect(fetcher.mock.calls[0][0]).toBe("/api/v1/conversations/c1/runs");
      expect(JSON.parse(String(fetcher.mock.calls[0][1]?.body))).toEqual(payload);
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("maps the frontend thinking toggle to canonical reasoning modes only", () => {
    expect(REASONING_EFFORTS).toEqual(["low", "high", "max"]);
    expect(DEFAULT_REASONING_EFFORT).toBe("high");
    expect(buildReasoning(false, "max")).toBe("off");
    expect(buildReasoning(true, "low")).toBe("low");
    expect(buildReasoning(true, "high")).toBe("high");
    expect(buildReasoning(true, "max")).toBe("max");
  });
});

describe("auth registration contract", () => {
  it("returns token and user from registration without embedded gateway key coupling", async () => {
    const payload = {
      token: "jwt-token",
      user: { id: "user-1", username: "alice", email: "alice@example.edu" },
    };
    const fetcher = vi.fn().mockResolvedValue(new Response(JSON.stringify({ code: 0, data: payload })));
    vi.stubGlobal("fetch", fetcher);
    try {
      expect(await api.register({
        username: "alice", email: "alice@example.edu", password: "password123",
      })).toEqual(payload);
      expect(fetcher.mock.calls[0][0]).toBe("/api/v1/auth/register");
    } finally {
      vi.unstubAllGlobals();
    }
  });
});

describe("model catalog contract", () => {
  it("lists configured models with providers and posts the selected model", async () => {
    const catalog = {
      data: [{
        id: "nvidia/model-a",
        object: "model",
        provider: "nvidia",
        owned_by: "nvidia",
        vision: true,
        context_window: 131072,
        max_output_tokens: 4096,
        input_budget: 126976,
        reasoning_modes: ["low", "high"],
      }],
      current: "nvidia/model-a",
    };
    const fetcher = vi.fn()
      .mockResolvedValueOnce(new Response(JSON.stringify({ code: 0, data: catalog })))
      .mockResolvedValueOnce(new Response(JSON.stringify({ code: 0, data: { current: "nvidia/model-a" } })));
    vi.stubGlobal("fetch", fetcher);
    try {
      expect(await api.listModels()).toEqual(catalog);
      expect(await api.selectModel("nvidia/model-a")).toEqual({ current: "nvidia/model-a" });
      expect(fetcher.mock.calls[0][0]).toBe("/api/v1/models");
      expect(fetcher.mock.calls[1][0]).toBe("/api/v1/models/select");
      expect(fetcher.mock.calls[1][1].method).toBe("POST");
      expect(JSON.parse(fetcher.mock.calls[1][1].body)).toEqual({ model: "nvidia/model-a" });
    } finally {
      vi.unstubAllGlobals();
    }
  });
});

describe("failure correlation", () => {
  it.each([
    [JSON.stringify({ code: 50000, message: "服务内部错误" }), "服务内部错误"],
    ["upstream unavailable", "Bad Gateway"],
  ])("keeps the request ID for JSON and proxy errors", async (body, expected) => {
    const error = await parseErrorResponse(new Response(body, {
      status: 502, statusText: "Bad Gateway", headers: { "X-Request-ID": "request-test" },
    }));
    expect(error.requestId).toBe("request-test");
    expect(error.message).toBe(expected);
  });

  it("shows a copyable run identifier alongside the failed answer", () => {
    const html = renderToStaticMarkup(createElement(MessageList, {
      messages: [{
        id: 1, turn_id: 1, clientId: "failed", role: "assistant", content: "", status: "failed",
        created_at: "", run_id: "run-test", errorMessage: "模型调用失败",
      }],
      loading: false, streaming: false, onRetry: () => undefined, onPreviewAttachment: () => undefined,
    }));
    expect(html).toContain("运行编号：run-test");
    expect(html).toContain("复制错误信息");
  });
});
