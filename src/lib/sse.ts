import { api, ApiError, authHeaders, parseErrorResponse } from "@/lib/api";
import type {
  ContextEventData,
  DoneEventData,
  ErrorEventData,
  MessageEventData,
  ProgressEventData,
  ThinkingEventData,
  UsageEventData,
} from "@/types/api";

export interface StreamHandlers {
  onOpen?: (runId: string) => void;
  onEnd?: (data: { status?: string; message?: string }) => void;
  onProgress?: (data: ProgressEventData) => void;
  onThinking?: (data: ThinkingEventData) => void;
  onMessage?: (data: MessageEventData) => void;
  onUsage?: (data: UsageEventData) => void;
  onContext?: (data: ContextEventData) => void;
  onError?: (data: ErrorEventData) => void;
  onDone?: (data: DoneEventData) => void;
}

export interface ParsedSseFrame {
  event: string;
  data: string;
}

/**
 * 解析单段 SSE 文本流（支持跨 chunk 粘包、CRLF 与标准 SSE `:` 注释行）。
 */
export function extractSseFrames(buffer: string): {
  frames: ParsedSseFrame[];
  remainder: string;
} {
  const normalized = buffer.replace(/\r\n/g, "\n");
  const blocks = normalized.split("\n\n");
  const remainder = blocks.pop() ?? "";
  const frames: ParsedSseFrame[] = [];

  for (const block of blocks) {
    if (!block.trim()) continue;
    let eventName = "message";
    const dataLines: string[] = [];

    for (const rawLine of block.split("\n")) {
      if (rawLine.startsWith(":")) continue; // 遵循 W3C SSE 规范忽略注释行
      if (rawLine.startsWith("event:")) {
        eventName = rawLine.slice(6).trim();
      } else if (rawLine.startsWith("data:")) {
        const val = rawLine.slice(5);
        dataLines.push(val.startsWith(" ") ? val.slice(1) : val);
      }
    }

    if (dataLines.length > 0) {
      frames.push({ event: eventName, data: dataLines.join("\n") });
    }
  }

  return { frames, remainder };
}

export function dispatchSseFrame(frame: ParsedSseFrame, handlers: StreamHandlers): void {
  let parsed: unknown;
  try {
    parsed = JSON.parse(frame.data);
  } catch {
    throw new Error("服务端返回了损坏的 SSE 数据");
  }

  switch (frame.event) {
    case "progress":
      handlers.onProgress?.(parsed as ProgressEventData);
      break;
    case "thinking":
      handlers.onThinking?.(parsed as ThinkingEventData);
      break;
    case "message":
      handlers.onMessage?.(parsed as MessageEventData);
      break;
    case "usage":
      handlers.onUsage?.(parsed as UsageEventData);
      break;
    case "context":
      handlers.onContext?.(parsed as ContextEventData);
      break;
    case "error":
      handlers.onError?.(parsed as ErrorEventData);
      break;
    case "done":
      handlers.onDone?.(parsed as DoneEventData);
      break;
  }
}

async function consumeSseStream(
  runId: string,
  after: number,
  consume: (frame: ParsedSseFrame) => void,
  signal?: AbortSignal,
): Promise<void> {
  const res = await fetch(`/api/v1/runs/${encodeURIComponent(runId)}/events?after=${after}`, {
    headers: authHeaders({ Accept: "text/event-stream" }), signal,
  });
  if (!res.ok) throw await parseErrorResponse(res);
  if (!res.body) throw new ApiError(res.status, 50000, "服务端未返回事件流", res.headers.get("X-Request-ID"));
  const reader = res.body.getReader();
  const decoder = new TextDecoder("utf-8", { fatal: true });
  let buffer = "";
  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      try {
        buffer += decoder.decode(value, { stream: true });
      } catch (cause) {
        throw new Error("服务端事件流包含非法 UTF-8", { cause });
      }
      const parsed = extractSseFrames(buffer);
      buffer = parsed.remainder;
      for (const frame of parsed.frames) consume(frame);
    }
    buffer += decoder.decode();
    if (buffer.trim()) {
      for (const frame of extractSseFrames(buffer + "\n\n").frames) consume(frame);
    }
  } finally {
    try { await reader.cancel(); } finally { reader.releaseLock(); }
  }
}

export async function streamRun(
  runId: string, handlers: StreamHandlers, signal?: AbortSignal,
): Promise<void> {
  let cursor = 0;
  let ended = false;
  let saved = false;
  handlers.onOpen?.(runId);
  while (!ended) {
    signal?.throwIfAborted();
    try {
      await consumeSseStream(runId, cursor, (frame) => {
        const data = JSON.parse(frame.data) as { cursor: number; status?: string; message?: string };
        if (frame.event === "end") {
          ended = true;
          handlers.onEnd?.(data);
          if (!saved && data.status !== "cancelled") throw new Error(data.message || "运行已结束，未获得已保存的回答");
          return;
        }
        if (data.cursor <= cursor) return;
        dispatchSseFrame(frame, handlers);
        cursor = data.cursor;
        if (frame.event === "done") saved = true;
      }, signal);
      if (!ended) throw new TypeError("事件连接已断开");
    } catch (error) {
      if (signal?.aborted || !(error instanceof TypeError)) throw error;
      // 只重连观察流，绝不重新提交运行。
      await new Promise<void>((resolve, reject) => {
        const abort = () => { clearTimeout(timer); reject(signal?.reason); };
        const timer = setTimeout(() => {
          signal?.removeEventListener("abort", abort);
          resolve();
        }, 1000);
        signal?.addEventListener("abort", abort, { once: true });
      });
    }
  }
}

export async function streamNewRun(
  conversationId: string,
  payload: { content?: string; attachment_ids?: string[]; enable_thinking?: boolean },
  handlers: StreamHandlers, signal?: AbortSignal,
): Promise<void> {
  const run = await api.startRun(conversationId, payload);
  await streamRun(run.id, handlers, signal);
}
