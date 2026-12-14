import { describe, expect, it, vi } from "vitest";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { MessageList } from "@/components/chat/MessageList";
import { dispatchSseFrame, extractSseFrames } from "@/lib/sse";
import { clearModelProgress, updateProgress, updateTool } from "@/lib/messageBlocks";
import type { ProgressEventData } from "@/types/api";

describe("SSE frame parser and dispatcher", () => {
  it("dispatches call lifecycle progress without creating message or tool ledger events", () => {
    const onProgress = vi.fn();
    const onMessage = vi.fn();
    const data: ProgressEventData = { type: "progress", agent: "tutor", call_id: "m1", phase: "model", name: "model", state: "running", elapsed_ms: 15_000 };
    const { frames } = extractSseFrames(`event: progress\ndata: ${JSON.stringify(data)}\n\n`);
    dispatchSseFrame(frames[0], { onProgress, onMessage });
    expect(onProgress).toHaveBeenCalledWith(data);
    expect(onMessage).not.toHaveBeenCalled();
  });

  it.each([
    ["model", "model", 60_000, "等待模型响应", "60.0 s", undefined],
    ["prepare", "正在检索历史记忆", 1200, "正在检索历史记忆", "1.2 s", undefined],
    ["summary", "summary", 3500, "正在整理上下文", "3.5 s", undefined],
    ["model", "model", 2000, "等待模型响应", "第 2 次重试", 2],
  ] as const)(
    "shows non-tool call progress after existing text: %s",
    (phase, name, elapsed_ms, label, detail, attempt) => {
      const event: ProgressEventData = {
        type: "progress",
        agent: "tutor",
        call_id: "c1",
        phase,
        name,
        elapsed_ms,
        attempt,
        state: "running",
      };
      const props = {
        messages: [
          {
            id: 0,
            clientId: "a1",
            role: "assistant",
            content: "先处理文件",
            status: "streaming" as const,
            created_at: "",
            blocks: [{ type: "text" as const, text: "先处理文件" }],
            progress: updateProgress(undefined, event, 1000),
          },
        ],
        loading: false,
        streaming: true,
        onRetry: vi.fn(),
        onPreviewAttachment: vi.fn(),
      };
      const html = renderToStaticMarkup(createElement(MessageList, props));
      expect(html).toContain(label);
      expect(html).toContain(detail);
      expect(html).toContain('role="status"');
      const finished = renderToStaticMarkup(
        createElement(MessageList, {
          ...props,
          streaming: false,
          messages: [{ ...props.messages[0], status: "completed" }],
        }),
      );
      expect(finished).not.toContain(label);
    },
  );

  it("renders running tool once in ToolExecutionLedger without duplicate bottom status pill", () => {
    const toolEvent: ProgressEventData = {
      type: "progress",
      agent: "tutor",
      call_id: "c1",
      phase: "tool",
      name: "write_file",
      args: { file_path: "notes.md", bytes: 2048 },
      elapsed_ms: 0,
      state: "running",
    };
    const progress = updateProgress(undefined, toolEvent);
    expect(progress).toEqual({});
    const html = renderToStaticMarkup(
      createElement(MessageList, {
        messages: [
          {
            id: 0,
            clientId: "a1",
            role: "assistant",
            content: "",
            status: "streaming",
            created_at: "",
            blocks: updateTool([], toolEvent, 1000),
            progress,
          },
        ],
        loading: false,
        streaming: true,
        onRetry: vi.fn(),
        onPreviewAttachment: vi.fn(),
      }),
    );
    expect(html).toContain("正在创建文件");
    expect(html).toContain("notes.md");
    expect(html).not.toContain('role="status"');
  });

  it("keeps parallel model calls until their own terminal event and filters tool phase", () => {
    const first: ProgressEventData = { type: "progress", agent: "worker", call_id: "c1", phase: "model", name: "model", state: "running", elapsed_ms: 0 };
    const second: ProgressEventData = { ...first, agent: "explorer" };
    let calls = updateProgress(updateProgress(undefined, first, 100), second, 200);
    expect(Object.keys(calls)).toHaveLength(2);
    calls = updateProgress(calls, { ...first, state: "completed", elapsed_ms: 100 });
    expect(Object.values(calls)).toMatchObject([{ ...second, startedAt: 200 }]);
    calls = updateProgress(calls, { ...second, state: "cancelled", elapsed_ms: 200 });
    expect(calls).toEqual({});
    expect(updateProgress(calls, { ...first, state: "failed" })).toEqual({});
  });

  it("clears tutor model waiting state once text or thinking arrives while keeping other progress", () => {
    const tutorModel: ProgressEventData = {
      type: "progress", agent: "tutor", call_id: "m1", phase: "model", name: "model", state: "running", elapsed_ms: 0,
    };
    const tutorSummary: ProgressEventData = {
      type: "progress", agent: "tutor", call_id: "s1", phase: "summary", name: "summary", state: "running", elapsed_ms: 0,
    };
    const workerModel: ProgressEventData = {
      type: "progress", agent: "worker", parent_call_id: "t1", call_id: "m2", phase: "model", name: "model", state: "running", elapsed_ms: 0,
    };
    let calls = updateProgress(undefined, tutorModel, 100);
    calls = updateProgress(calls, tutorSummary, 100);
    calls = updateProgress(calls, workerModel, 100);

    // 收到其他调用 ID 的分片或摘要进度时，不应清除对应等待状态
    expect(Object.keys(clearModelProgress(calls, "other") ?? {})).toHaveLength(3);
    expect(Object.keys(clearModelProgress(calls, "s1") ?? {})).toHaveLength(3);

    const afterChunk = clearModelProgress(calls, "m1");
    expect(afterChunk?.["tutor::m1"]).toBeUndefined();
    expect(afterChunk?.["tutor::s1"]).toBeDefined();
    expect(afterChunk?.["worker:t1:m2"]).toBeDefined();
  });

  it("keeps repeated tool IDs in different subagent invocations separate", () => {
    const first: ProgressEventData = { type: "progress", agent: "worker", parent_call_id: "task1", call_id: "call1", phase: "tool", name: "execute", state: "running", elapsed_ms: 0 };
    const second = { ...first, parent_call_id: "task2" };
    let blocks = updateTool(updateTool([], first, 100), second, 200);
    blocks = updateTool(blocks, { ...first, state: "completed", elapsed_ms: 50, result: "ok" }, 300);
    expect(blocks[0]).toMatchObject({
      type: "tools",
      steps: [
        { callId: "call1", parentCallId: "task1", status: "completed", elapsedMs: 50, startedAt: 100 },
        { callId: "call1", parentCallId: "task2", status: "running", startedAt: 200 },
      ],
    });
  });

  it("rejects damaged JSON instead of silently skipping a frame", () => {
    expect(() => dispatchSseFrame({ event: "progress", data: "{broken" }, {})).toThrow("损坏");
  });

  it("handles chunk boundaries, CRLF, and heartbeat comments", () => {
    const chunk1 = ": ping\r\n\r\nevent: message\r\ndata: {\"text\":\"你好\"}\r\n\r\nevent: progress\ndata: {\"name\":\"exe";
    const first = extractSseFrames(chunk1);
    expect(first.frames).toHaveLength(1);
    expect(first.frames[0]).toEqual({ event: "message", data: '{"text":"你好"}' });

    const chunk2 = first.remainder + "cute\",\"call_id\":\"c1\"}\n\n";
    const second = extractSseFrames(chunk2);
    expect(second.frames).toHaveLength(1);
    expect(second.frames[0]).toEqual({
      event: "progress",
      data: '{"name":"execute","call_id":"c1"}',
    });
    expect(second.remainder).toBe("");
  });

  it("dispatches thinking, reset message, tool lifecycle, context, error, and done events", () => {
    const onThinking = vi.fn();
    const onMessage = vi.fn();
    const onProgress = vi.fn();
    
    const onContext = vi.fn();
    const onError = vi.fn();
    const onDone = vi.fn();

    dispatchSseFrame(
      { event: "thinking", data: '{"text":"先拆解问题"}' },
      { onThinking },
    );
    dispatchSseFrame(
      { event: "message", data: '{"text":"","reset":true}' },
      { onMessage },
    );
    dispatchSseFrame(
      { event: "progress", data: '{"name":"skill","call_id":"sk-1"}' },
      { onProgress },
    );
    dispatchSseFrame(
      { event: "progress", data: '{"name":"skill","call_id":"sk-1","result":"ok","elapsed_ms":42}' },
      { onProgress },
    );
    dispatchSseFrame(
      {
        event: "context",
        data: '{"context_tokens":2048,"context_window":128000,"context_breakdown":{"system":500,"tools":300,"summary":0,"user":248,"assistant":400,"tool_results":600}}',
      },
      { onContext },
    );
    dispatchSseFrame(
      { event: "error", data: '{"message":"上游服务暂时不可用，请重试","retryable":true}' },
      { onError },
    );
    dispatchSseFrame(
      {
        event: "done",
        data: '{"message_id":9,"status":"completed","elapsed_ms":1280,"thinking_ms":420,"context_tokens":2048,"context_window":128000}',
      },
      { onDone },
    );

    expect(onThinking).toHaveBeenCalledWith({ text: "先拆解问题" });
    expect(onMessage).toHaveBeenCalledWith({ text: "", reset: true });
    expect(onProgress).toHaveBeenCalledWith({ name: "skill", call_id: "sk-1" });
    expect(onProgress).toHaveBeenCalledWith({
      name: "skill",
      call_id: "sk-1",
      result: "ok",
      elapsed_ms: 42,
    });
    expect(onContext).toHaveBeenCalledWith({
      context_tokens: 2048,
      context_window: 128000,
      context_breakdown: {
        system: 500,
        tools: 300,
        summary: 0,
        user: 248,
        assistant: 400,
        tool_results: 600,
      },
    });
    expect(onError).toHaveBeenCalledWith({
      message: "上游服务暂时不可用，请重试",
      retryable: true,
    });
    expect(onDone).toHaveBeenCalledWith({
      message_id: 9,
      status: "completed",
      elapsed_ms: 1280,
      thinking_ms: 420,
      context_tokens: 2048,
      context_window: 128000,
    });
  });
});

describe("persistent run transport", () => {
  it("delivers a saved failed answer before its terminal end event", async () => {
    const { streamRun } = await import("@/lib/sse");
    const observed: string[] = [];
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response([
      'event: error\ndata: {"cursor":1,"message":"模型调用失败"}\n\n',
      'event: done\ndata: {"cursor":2,"message_id":5,"status":"failed"}\n\n',
      'event: end\ndata: {"cursor":2,"status":"failed","message":"模型调用失败"}\n\n',
    ].join(""))));
    try {
      await streamRun("r1", {
        onError: () => observed.push("error"),
        onDone: () => observed.push("done"),
        onEnd: () => observed.push("end"),
      });
      expect(observed).toEqual(["error", "done", "end"]);
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it.each(["interrupted", "failed"])("accepts a saved %s answer on reconnect without fabricating done", async (status) => {
    const { streamRun } = await import("@/lib/sse");
    const onDone = vi.fn();
    const onEnd = vi.fn();
    const data = { cursor: 7, message_id: 23, status, message: "请检查工作区" };
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(`event: end\ndata: ${JSON.stringify(data)}\n\n`)));
    try {
      await streamRun("r1", { onDone, onEnd });
      expect(onDone).not.toHaveBeenCalled();
      expect(onEnd).toHaveBeenCalledWith(data);
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("rejects failed regeneration without claiming that a replacement answer was saved", async () => {
    const { streamRun } = await import("@/lib/sse");
    const onDone = vi.fn();
    const onEnd = vi.fn();
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(
      'event: end\ndata: {"cursor":0,"status":"failed","message":"重生成失败"}\n\n',
    )));
    try {
      await expect(streamRun("regenerate", { onDone, onEnd })).rejects.toThrow("重生成失败");
      expect(onDone).not.toHaveBeenCalled();
      expect(onEnd).toHaveBeenCalledWith({ cursor: 0, status: "failed", message: "重生成失败" });
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("reconnects with the last cursor, ignores duplicates, and reports updated cursor", async () => {
    const { streamRun } = await import("@/lib/sse");
    vi.useFakeTimers();
    const frame = (event: string, data: object) => `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`;
    const first = frame("message", { cursor: 1, text: "第一段" });
    const second = first + frame("message", { cursor: 2, text: "第二段" }) + frame("done", { cursor: 3, status: "completed" }) + frame("end", { cursor: 3, status: "completed" });
    const fetcher = vi.fn().mockResolvedValueOnce(new Response(first)).mockResolvedValueOnce(new Response(second));
    vi.stubGlobal("fetch", fetcher);
    const onMessage = vi.fn();
    const onDone = vi.fn();
    const onCursor = vi.fn();
    try {
      const running = streamRun("r1", { onMessage, onDone }, undefined, { after: 0, onCursor });
      await vi.advanceTimersByTimeAsync(1100);
      await running;
      expect(fetcher).toHaveBeenCalledTimes(2);
      expect(fetcher.mock.calls[1][0]).toContain("after=1");
      expect(onMessage.mock.calls.map(([data]) => data.text)).toEqual(["第一段", "第二段"]);
      expect(onDone).toHaveBeenCalledTimes(1);
      expect(onCursor).toHaveBeenLastCalledWith(3);
    } finally {
      vi.unstubAllGlobals();
      vi.useRealTimers();
    }
  });

  it("dispatches user run snapshot and run_status updates", async () => {
    const { streamUserRunEvents } = await import("@/lib/sse");
    const ctrl = new AbortController();
    const onSnapshot = vi.fn();
    const onStatus = vi.fn(() => ctrl.abort());
    const body = [
      'event: snapshot\ndata: {"runs":[{"conversation_id":"c1","run_id":"r1","status":"running","action":"send","created_at":"2026-01-01T00:00:00Z","error":""}]}\n\n',
      'event: run_status\ndata: {"conversation_id":"c1","run_id":"r1","status":"completed","action":"send","created_at":"2026-01-01T00:00:00Z","error":""}\n\n',
    ].join("");
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(body)));
    try {
      await streamUserRunEvents({ onSnapshot, onStatus }, ctrl.signal);
      expect(onSnapshot).toHaveBeenCalledTimes(1);
      expect(onStatus).toHaveBeenCalledWith(expect.objectContaining({ conversation_id: "c1", status: "completed" }));
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("aborts only the event subscription without calling the cancel endpoint", async () => {
    const { streamRun } = await import("@/lib/sse");
    const ctrl = new AbortController();
    ctrl.abort();
    const fetcher = vi.fn();
    vi.stubGlobal("fetch", fetcher);
    try {
      await expect(streamRun("r1", {}, ctrl.signal)).rejects.toMatchObject({ name: "AbortError" });
      expect(fetcher).not.toHaveBeenCalled();
    } finally {
      vi.unstubAllGlobals();
    }
  });
});

it("handles cancellation before an assistant response without fabricating a saved answer", async () => {
  const { streamRun } = await import("@/lib/sse");
  const onDone = vi.fn();
  const onEnd = vi.fn();
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response('event: end\ndata: {"cursor":0,"status":"cancelled","message":"任务已停止"}\n\n')));
  try {
    await streamRun("queued", { onDone, onEnd });
    expect(onDone).not.toHaveBeenCalled();
    expect(onEnd).toHaveBeenCalledWith({ cursor: 0, status: "cancelled", message: "任务已停止" });
  } finally {
    vi.unstubAllGlobals();
  }
});
