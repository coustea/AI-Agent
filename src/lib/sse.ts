import { ApiError, authHeaders, notifyUnauthorized, parseErrorResponse } from "@/lib/api";
import type {
  ContextEventData,
  DoneEventData,
  ErrorEventData,
  MessageEventData,
  ProgressEventData,
  ThinkingEventData,
  UsageEventData,
  UserRunSnapshotEvent,
  UserRunStatusEvent,
} from "@/types/api";

interface EndEventData {
  status?: string;
  message?: string;
  message_id?: number | null;
}

interface StreamHandlers {
  onOpen?: (runId: string) => void;
  onEnd?: (data: EndEventData) => void;
  onProgress?: (data: ProgressEventData) => void;
  onThinking?: (data: ThinkingEventData) => void;
  onMessage?: (data: MessageEventData) => void;
  onUsage?: (data: UsageEventData) => void;
  onContext?: (data: ContextEventData) => void;
  onError?: (data: ErrorEventData) => void;
  onDone?: (data: DoneEventData) => void;
}

interface ParsedSseFrame {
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

function parseSseJson(raw: string): unknown {
  try {
    return JSON.parse(raw);
  } catch {
    throw new Error("服务端返回了损坏的 SSE 数据");
  }
}

function dispatchParsedFrame(event: string, parsed: unknown, handlers: StreamHandlers): void {
  switch (event) {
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

export function dispatchSseFrame(frame: ParsedSseFrame, handlers: StreamHandlers): void {
  dispatchParsedFrame(frame.event, parseSseJson(frame.data), handlers);
}

async function consumeSseResponse(
  url: string,
  consume: (frame: ParsedSseFrame) => void,
  signal?: AbortSignal,
): Promise<void> {
  const res = await fetch(url, {
    headers: authHeaders({ Accept: "text/event-stream" }),
    signal,
  });
  if (res.status === 401) notifyUnauthorized();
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

function isTransientSseError(error: unknown): boolean {
  if (error instanceof TypeError) return true;
  return error instanceof ApiError && (error.status === 502 || error.status === 503 || error.status === 504);
}

const MAX_RECONNECT_DELAY_MS = 15_000;

async function waitReconnectDelay(attempt: number, signal?: AbortSignal): Promise<void> {
  // 指数退避（1s -> 2s -> 4s -> 8s -> 上限 15s）叠加随机抖动，避免服务端短暂不可用时每秒洪泛重连。
  const baseMs = Math.min(MAX_RECONNECT_DELAY_MS, 1000 * 2 ** Math.min(attempt, 4));
  const jitterMs = Math.floor(Math.random() * 250);
  await new Promise<void>((resolve, reject) => {
    const abort = () => { clearTimeout(timer); reject(signal?.reason); };
    const timer = setTimeout(() => {
      signal?.removeEventListener("abort", abort);
      resolve();
    }, baseMs + jitterMs);
    signal?.addEventListener("abort", abort, { once: true });
  });
}

interface StreamRunOptions {
  after?: number;
  saved?: boolean;
  onCursor?: (cursor: number) => void;
}

export async function streamRun(
  runId: string,
  handlers: StreamHandlers,
  signal?: AbortSignal,
  options?: StreamRunOptions,
): Promise<void> {
  let cursor = options?.after ?? 0;
  let ended = false;
  let saved = options?.saved ?? false;
  let reconnectAttempt = 0;
  handlers.onOpen?.(runId);
  while (!ended) {
    signal?.throwIfAborted();
    try {
      await consumeSseResponse(
        `/api/v1/runs/${encodeURIComponent(runId)}/events?after=${cursor}`,
        (frame) => {
          reconnectAttempt = 0;
          const data = parseSseJson(frame.data) as EndEventData & { cursor: number };
          if (frame.event === "end") {
            ended = true;
            handlers.onEnd?.(data);
            if (!saved && data.message_id == null && data.status !== "cancelled") {
              throw new Error(data.message || "运行已结束，未获得已保存的回答");
            }
            return;
          }
          if (data.cursor <= cursor) return;
          dispatchParsedFrame(frame.event, data, handlers);
          cursor = data.cursor;
          options?.onCursor?.(cursor);
          if (frame.event === "done") saved = true;
        },
        signal,
      );
      if (!ended) throw new TypeError("事件连接已断开");
    } catch (error) {
      if (signal?.aborted || !isTransientSseError(error)) throw error;
      // 只重连观察流，绝不重新提交运行。
      await waitReconnectDelay(reconnectAttempt, signal);
      reconnectAttempt += 1;
    }
  }
}

interface UserRunStreamHandlers {
  onSnapshot?: (data: UserRunSnapshotEvent) => void;
  onStatus?: (data: UserRunStatusEvent) => void;
}

export async function streamUserRunEvents(
  handlers: UserRunStreamHandlers,
  signal?: AbortSignal,
): Promise<void> {
  let reconnectAttempt = 0;
  while (!signal?.aborted) {
    signal?.throwIfAborted();
    try {
      await consumeSseResponse(
        "/api/v1/runs/stream",
        (frame) => {
          reconnectAttempt = 0;
          const parsed = parseSseJson(frame.data);
          if (frame.event === "snapshot") {
            handlers.onSnapshot?.(parsed as UserRunSnapshotEvent);
          } else if (frame.event === "run_status") {
            handlers.onStatus?.(parsed as UserRunStatusEvent);
          }
        },
        signal,
      );
      if (signal?.aborted) return;
      throw new TypeError("状态连接已断开");
    } catch (error) {
      if (signal?.aborted || !isTransientSseError(error)) throw error;
      await waitReconnectDelay(reconnectAttempt, signal);
      reconnectAttempt += 1;
    }
  }
}
