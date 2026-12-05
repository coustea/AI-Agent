import { describe, expect, it, vi } from "vitest";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { api, parseErrorResponse } from "@/lib/api";
import { MessageList } from "@/components/chat/MessageList";
import type { StartRunPayload } from "@/types/api";

describe("chat run content contract", () => {
  it.each<StartRunPayload>([
    { action: "send", content: [{ type: "image", attachment_id: "image-1" }] },
    { action: "send", content: [{ type: "text", text: "对比附件" }, { type: "file", attachment_id: "file-1" }, { type: "image", attachment_id: "image-1" }] },
    { action: "regenerate", enable_thinking: false },
  ])("submits the explicit action and ordered content: $action", async (payload) => {
    const run = { id: "r1", conversation_id: "c1", status: "queued" };
    const fetcher = vi.fn().mockResolvedValue(new Response(JSON.stringify({ code: 0, data: run })));
    vi.stubGlobal("fetch", fetcher);
    try {
      expect(await api.startRun("c1", payload)).toEqual(run);
      expect(fetcher.mock.calls[0][0]).toBe("/api/v1/conversations/c1/runs");
      expect(JSON.parse(fetcher.mock.calls[0][1].body)).toEqual(payload);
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
    expect(error.message).toContain(expected);
    expect(error.message).toContain("请求编号：request-test");
  });

  it("shows a copyable run identifier alongside the failed answer", () => {
    const html = renderToStaticMarkup(createElement(MessageList, {
      messages: [{
        id: 1, clientId: "failed", role: "assistant", content: "", status: "failed",
        created_at: "", run_id: "run-test", errorMessage: "模型调用失败",
      }],
      loading: false, streaming: false, onRetry: () => undefined, onPreviewAttachment: () => undefined,
    }));
    expect(html).toContain("运行编号：run-test");
    expect(html).toContain("复制错误信息");
  });
});
