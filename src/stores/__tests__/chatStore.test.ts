// chatStore.test.ts 验证运行 SSE 分片按短窗口合并提交，以及语义边界立即刷新消息时间线。
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { api } from "@/lib/api";
import { createEmptySession } from "@/lib/chatSession";
import type { StreamHandlers } from "@/lib/sse";
import { useChatStore } from "@/stores/chatStore";

const harness = vi.hoisted(() => ({
  handlers: null as unknown,
}));

vi.mock("@/lib/sse", () => ({
  streamRun: vi.fn(
    (_runId: string, handlers: unknown, signal?: AbortSignal) =>
      new Promise<void>((_resolve, reject) => {
        harness.handlers = handlers;
        signal?.addEventListener(
          "abort",
          () => reject(new DOMException("Aborted", "AbortError")),
          { once: true },
        );
      }),
  ),
  streamUserRunEvents: vi.fn(),
}));

vi.mock("sonner", () => ({
  toast: { error: vi.fn(), success: vi.fn() },
}));

describe("chatStore streaming updates", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    harness.handlers = null;
    useChatStore.getState().reset();
    useChatStore.setState({
      conversations: [{
        id: "c1",
        title: "",
        active_run: null,
        created_at: "",
        updated_at: "",
      }],
      activeId: "c1",
      sessions: {
        c1: { ...createEmptySession(), loaded: true, outputsLoaded: true },
      },
      loadingConversations: false,
    });
    vi.spyOn(api, "startRun").mockResolvedValue({
      id: "r1",
      conversation_id: "c1",
      turn_id: 1,
      status: "queued",
      action: "send",
      error: "",
      created_at: "",
    });
  });

  afterEach(async () => {
    useChatStore.getState().reset();
    await Promise.resolve();
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it("merges text chunks into one timed store update and flushes before progress", async () => {
    await useChatStore.getState().sendMessage([{ id: "d1", type: "text", text: "你好" }]);
    const handlers = harness.handlers as StreamHandlers;
    expect(handlers.onMessage).toBeTypeOf("function");

    const beforeChunks = useChatStore.getState().sessions.c1;
    handlers.onMessage?.({ text: "你", call_id: "m1" });
    handlers.onMessage?.({ text: "好", call_id: "m1" });
    expect(useChatStore.getState().sessions.c1).toBe(beforeChunks);

    await vi.advanceTimersByTimeAsync(49);
    expect(useChatStore.getState().sessions.c1).toBe(beforeChunks);
    await vi.advanceTimersByTimeAsync(1);

    const flushed = useChatStore.getState().sessions.c1;
    expect(flushed).not.toBe(beforeChunks);
    expect(flushed.messages.find((m) => m.role === "assistant")?.blocks).toEqual([
      { type: "text", text: "你好", callId: "m1" },
    ]);

    handlers.onMessage?.({ text: "尾", call_id: "m1" });
    handlers.onProgress?.({
      type: "progress",
      agent: "tutor",
      call_id: "t1",
      phase: "tool",
      name: "read_file",
      state: "running",
      elapsed_ms: 0,
    });
    const afterProgress = useChatStore.getState().sessions.c1;
    expect(afterProgress).not.toBe(flushed);
    const blocks = afterProgress.messages.find((m) => m.role === "assistant")?.blocks ?? [];
    expect(blocks[0]).toEqual({ type: "text", text: "你好尾", callId: "m1" });
    expect(blocks.some((block) => block.type === "tools")).toBe(true);
  });
});
