import { describe, expect, it } from "vitest";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { parseErrorResponse } from "@/lib/api";
import { MessageList } from "@/components/chat/MessageList";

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
