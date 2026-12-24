// sse.test.ts 覆盖基于 eventsource-parser 的 SSE 传输、断点重连与进度时间线渲染。
import { afterEach, describe, expect, it, vi } from "vitest";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";

import { MessageList } from "@/components/chat/MessageList";
import { clearTutorModelProgress, updateProgress, updateTimelineProgress } from "@/lib/messageTimeline";
import { streamRun, streamUserRunEvents } from "@/lib/sse";
import type { ProgressEventData } from "@/types/api";

function chunkedSseResponse(chunks: string[]): Response {
  const encoder = new TextEncoder();
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      for (const chunk of chunks) controller.enqueue(encoder.encode(chunk));
      controller.close();
    },
  });
  return new Response(stream);
}

describe("SSE stream parsing and progress rendering", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  it("handles chunk boundaries, CRLF, heartbeat comments, and dispatches thinking/message/progress", async () => {
    const onThinking = vi.fn();
    const onMessage = vi.fn();
    const onProgress = vi.fn();
    const onEnd = vi.fn();

    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(
        chunkedSseResponse([
          ": ping\r\n\r\nevent: thinking\r\ndata: {\"text\":\"先拆解问题\"}\r\n\r\nevent: message\r\ndata: {\"text\":\"你好\",\"call_id\":\"m1\"}\r\n\r\nevent: progress\ndata: {\"name\":\"exe",
          'cute","call_id":"c1","result":"ok","elapsed_ms":42}\n\nevent: end\ndata: {"status":"completed"}\n\n',
        ]),
      ),
    );

    await streamRun("r1", { onThinking, onMessage, onProgress, onEnd });

    expect(onThinking).toHaveBeenCalledWith({ text: "先拆解问题" });
    expect(onMessage).toHaveBeenCalledWith({ text: "你好", call_id: "m1" });
    expect(onProgress).toHaveBeenCalledWith({
      name: "execute",
      call_id: "c1",
      result: "ok",
      elapsed_ms: 42,
    });
    expect(onEnd).toHaveBeenCalledWith({ status: "completed", error: undefined, cursor: undefined });
  });

  it("rejects damaged JSON instead of silently skipping a frame", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response("event: progress\ndata: {broken\n\n")));
    await expect(streamRun("r1", {})).rejects.toThrow("损坏");
  });

  it("shows model progress after existing text and hides it after completion", () => {
    const event: ProgressEventData = {
      type: "progress",
      agent: "tutor",
      call_id: "c1",
      phase: "model",
      name: "model",
      elapsed_ms: 60_000,
      state: "running",
    };
    const props = {
      messages: [
        {
          id: 0,
          clientId: "a1",
          role: "assistant" as const,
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
    expect(html).toContain("等待模型响应");
    expect(html).toContain("60.0 s");
    expect(html).toContain('role="status"');
    const finished = renderToStaticMarkup(
      createElement(MessageList, {
        ...props,
        streaming: false,
        messages: [{ ...props.messages[0], status: "completed" }],
      }),
    );
    expect(finished).not.toContain("等待模型响应");
  });

  it("renders running tool once in ToolExecutionLedger without duplicate bottom status pill", () => {
    const toolEvent: ProgressEventData = {
      type: "progress",
      agent: "tutor",
      call_id: "c1",
      phase: "tool",
      name: "write_file",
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
            role: "assistant" as const,
            content: "",
            status: "streaming",
            created_at: "",
            blocks: updateTimelineProgress([], toolEvent, 1000),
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
      type: "progress", agent: "tutor", call_id: "response-id-not-known-at-start", phase: "model", name: "model", state: "running", elapsed_ms: 0,
    };
    const workerModel: ProgressEventData = {
      type: "progress", agent: "worker", parent_call_id: "t1", call_id: "m2", phase: "model", name: "model", state: "running", elapsed_ms: 0,
    };
    let calls = updateProgress(undefined, tutorModel, 100);
    calls = updateProgress(calls, workerModel, 100);

    const afterChunk = clearTutorModelProgress(calls);
    expect(Object.keys(afterChunk ?? {})).toEqual(["worker:t1:m2"]);
    expect(afterChunk?.["worker:t1:m2"]).toEqual({ ...workerModel, startedAt: 100 });
  });

  it("keeps repeated tool IDs in different subagent invocations separate", () => {
    const first: ProgressEventData = { type: "progress", agent: "worker", parent_call_id: "task1", call_id: "call1", phase: "tool", name: "execute", state: "running", elapsed_ms: 0 };
    const second = { ...first, parent_call_id: "task2" };
    let blocks = updateTimelineProgress(updateTimelineProgress([], first, 100), second, 200);
    blocks = updateTimelineProgress(blocks, { ...first, state: "completed", elapsed_ms: 50, result: "ok" }, 300);
    expect(blocks[0]).toMatchObject({
      type: "tools",
      steps: [
        { callId: "call1", parentCallId: "task1", status: "completed", elapsedMs: 50, startedAt: 100 },
        { callId: "call1", parentCallId: "task2", status: "running", startedAt: 200 },
      ],
    });
  });
});

describe("persistent run transport", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  it("dispatches streamed events and the single terminal end frame", async () => {
    const onMessage = vi.fn();
    const onEnd = vi.fn();
    const onCursor = vi.fn();
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response([
      'event: message\ndata: {"cursor":"1-0","text":"第一段","call_id":"m1"}\n\n',
      'event: end\ndata: {"cursor":"1-0","status":"failed","error":"模型调用失败"}\n\n',
    ].join(""))));
    await streamRun("r1", { onMessage, onEnd }, undefined, { after: "0", onCursor });
    expect(onMessage).toHaveBeenCalledWith(expect.objectContaining({ text: "第一段", call_id: "m1" }));
    expect(onCursor).toHaveBeenCalledWith("1-0");
    expect(onEnd).toHaveBeenCalledWith({ status: "failed", error: "模型调用失败", cursor: "1-0" });
  });

  it.each(["interrupted", "failed", "cancelled"] as const)(
    "accepts a %s terminal end frame without legacy done events",
    async (status) => {
      const onEnd = vi.fn();
      vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(
        `event: end\ndata: {"cursor":"7-0","status":"${status}","error":"任务已停止"}\n\n`,
      )));
      await streamRun("r1", { onEnd });
      expect(onEnd).toHaveBeenCalledWith({ status, error: "任务已停止", cursor: "7-0" });
    },
  );

  it("reconnects with the last cursor, ignores duplicate frames, and reports updated cursor", async () => {
    vi.useFakeTimers();
    const frame = (event: string, data: object) => `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`;
    const first = frame("message", { cursor: "1-0", text: "第一段", call_id: "m1" });
    const second = [
      frame("message", { cursor: "1-0", text: "第一段", call_id: "m1" }),
      frame("message", { cursor: "2-0", text: "第二段", call_id: "m1" }),
      frame("end", { cursor: "2-0", status: "completed", error: "" }),
    ].join("");
    const fetcher = vi.fn().mockResolvedValueOnce(new Response(first)).mockResolvedValueOnce(new Response(second));
    vi.stubGlobal("fetch", fetcher);
    const onMessage = vi.fn();
    const onEnd = vi.fn();
    const onCursor = vi.fn();
    const running = streamRun("r1", { onMessage, onEnd }, undefined, { after: "0", onCursor });
    await vi.advanceTimersByTimeAsync(1500);
    await running;
    expect(fetcher).toHaveBeenCalledTimes(2);
    expect(fetcher.mock.calls[1][0]).toContain("after=1-0");
    expect(onMessage.mock.calls.map(([data]) => data.text)).toEqual(["第一段", "第二段"]);
    expect(onCursor).toHaveBeenLastCalledWith("2-0");
    expect(onEnd).toHaveBeenCalledTimes(1);
    expect(onEnd).toHaveBeenCalledWith({ status: "completed", error: undefined, cursor: "2-0" });
  });

  it("dispatches user run snapshot and run_status updates", async () => {
    const ctrl = new AbortController();
    const onSnapshot = vi.fn();
    const onStatus = vi.fn(() => ctrl.abort());
    const body = [
      'event: snapshot\ndata: {"runs":[{"conversation_id":"c1","run_id":"r1","status":"running","action":"send","created_at":"2026-01-01T00:00:00Z","error":""}]}\n\n',
      'event: run_status\ndata: {"conversation_id":"c1","run_id":"r1","status":"completed","action":"send","created_at":"2026-01-01T00:00:00Z","error":""}\n\n',
    ].join("");
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(body)));
    await streamUserRunEvents({ onSnapshot, onStatus }, ctrl.signal);
    expect(onSnapshot).toHaveBeenCalledTimes(1);
    expect(onStatus).toHaveBeenCalledWith(expect.objectContaining({ conversation_id: "c1", status: "completed" }));
  });

  it("compares Redis Stream cursor segments numerically across digit boundaries and large integers", async () => {
    const frame = (event: string, data: object) => `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`;
    const onMessage = vi.fn();
    const onEnd = vi.fn();
    const onCursor = vi.fn();
    const body = [
      frame("message", { cursor: "1-9", text: "九", call_id: "m1" }),
      frame("message", { cursor: "1-10", text: "十", call_id: "m1" }),
      frame("message", { cursor: "1-10", text: "重复", call_id: "m1" }),
      frame("message", { cursor: "1-8", text: "旧帧", call_id: "m1" }),
      frame("message", { cursor: "9007199254740993-9", text: "大整数九", call_id: "m1" }),
      frame("message", { cursor: "9007199254740993-10", text: "大整数十", call_id: "m1" }),
      frame("end", { cursor: "9007199254740993-10", status: "completed" }),
    ].join("");
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(body)));
    await streamRun("r1", { onMessage, onEnd }, undefined, { after: "0", onCursor });
    expect(onMessage.mock.calls.map(([data]) => data.text)).toEqual(["九", "十", "大整数九", "大整数十"]);
    expect(onCursor.mock.calls.map(([cursor]) => cursor)).toEqual([
      "1-9", "1-10", "9007199254740993-9", "9007199254740993-10",
    ]);
    expect(onEnd).toHaveBeenCalledWith({
      status: "completed", error: undefined, cursor: "9007199254740993-10",
    });
  });

  it("handles invalid or missing cursors without advancing the subscription position", async () => {
    const frame = (event: string, data: object) => `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`;
    const onMessage = vi.fn();
    const onCursor = vi.fn();
    const fetcher = vi.fn().mockResolvedValue(new Response([
      frame("message", { cursor: "not-a-cursor", text: "坏游标", call_id: "m1" }),
      frame("message", { text: "无游标", call_id: "m1" }),
      frame("message", { cursor: "2-0", text: "有效帧", call_id: "m1" }),
      frame("end", { cursor: "2-0", status: "completed" }),
    ].join("")));
    vi.stubGlobal("fetch", fetcher);
    await streamRun("r1", { onMessage }, undefined, { after: "bad-cursor", onCursor });
    expect(fetcher.mock.calls[0][0]).toContain("after=0");
    expect(onMessage.mock.calls.map(([data]) => data.text)).toEqual(["坏游标", "无游标", "有效帧"]);
    expect(onCursor).toHaveBeenCalledTimes(1);
    expect(onCursor).toHaveBeenCalledWith("2-0");
  });

  it("reconnects from a numeric cursor and accepts the next sequence number", async () => {
    vi.useFakeTimers();
    const frame = (event: string, data: object) => `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`;
    const first = frame("message", { cursor: "1-9", text: "第九帧", call_id: "m1" });
    const second = [
      frame("message", { cursor: "1-9", text: "重复帧", call_id: "m1" }),
      frame("message", { cursor: "1-10", text: "第十帧", call_id: "m1" }),
      frame("end", { cursor: "1-10", status: "completed" }),
    ].join("");
    const fetcher = vi.fn().mockResolvedValueOnce(new Response(first)).mockResolvedValueOnce(new Response(second));
    vi.stubGlobal("fetch", fetcher);
    const onMessage = vi.fn();
    const running = streamRun("r1", { onMessage }, undefined, { after: "0" });
    await vi.advanceTimersByTimeAsync(1500);
    await running;
    expect(fetcher.mock.calls[1][0]).toContain("after=1-9");
    expect(onMessage.mock.calls.map(([data]) => data.text)).toEqual(["第九帧", "第十帧"]);
  });

  it("aborts only the event subscription without calling the cancel endpoint", async () => {
    const ctrl = new AbortController();
    ctrl.abort();
    const fetcher = vi.fn();
    vi.stubGlobal("fetch", fetcher);
    await expect(streamRun("r1", {}, ctrl.signal)).rejects.toMatchObject({ name: "AbortError" });
    expect(fetcher).not.toHaveBeenCalled();
  });
});
