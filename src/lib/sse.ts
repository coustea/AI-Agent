// sse.ts 基于 eventsource-parser 消费服务端 SSE 事件流，并提供指数退避断点重连。
import { EventSourceParserStream, type EventSourceMessage } from "eventsource-parser/stream";

import { ApiError, authHeaders, notifyUnauthorized, parseErrorResponse } from "@/lib/api";
import type {
  MessageEventData,
  ProgressEventData,
  RunEndEventData,
  ThinkingEventData,
  UserRunSnapshotEvent,
  UserRunStatusEvent,
} from "@/types/api";

export interface StreamHandlers {
  onOpen?: (runId: string) => void;
  onProgress?: (data: ProgressEventData) => void;
  onThinking?: (data: ThinkingEventData) => void;
  onMessage?: (data: MessageEventData) => void;
  onEnd?: (data: RunEndEventData) => void;
}

const MAX_RECONNECT_DELAY_MS = 15_000;

function parseSseJson(raw: string): unknown {
  try {
    return JSON.parse(raw);
  } catch {
    throw new Error("服务端返回了损坏的 SSE 数据");
  }
}

function isTransientSseError(error: unknown): boolean {
  if (error instanceof TypeError) return true;
  return error instanceof ApiError && (error.status === 502 || error.status === 503 || error.status === 504);
}

/** 指数退避（1s -> 2s -> 4s -> 8s -> 上限 15s）叠加随机抖动，支持 AbortSignal 立即中断。 */
async function waitReconnectDelay(attempt: number, signal?: AbortSignal): Promise<void> {
  const baseMs = Math.min(MAX_RECONNECT_DELAY_MS, 1000 * 2 ** Math.min(attempt, 4));
  const jitterMs = Math.floor(Math.random() * 250);
  await new Promise<void>((resolve, reject) => {
    const abort = () => {
      clearTimeout(timer);
      reject(signal?.reason);
    };
    const timer = setTimeout(() => {
      signal?.removeEventListener("abort", abort);
      resolve();
    }, baseMs + jitterMs);
    signal?.addEventListener("abort", abort, { once: true });
  });
}

/** 使用标准 EventSourceParserStream 解析单个 fetch 响应体，按 W3C 规范处理跨 chunk、CRLF 与注释行。 */
async function consumeSseResponse(
  url: string,
  consume: (frame: EventSourceMessage) => void,
  signal?: AbortSignal,
): Promise<void> {
  const res = await fetch(url, {
    headers: authHeaders({ Accept: "text/event-stream" }),
    signal,
  });
  if (res.status === 401) notifyUnauthorized();
  if (!res.ok) throw await parseErrorResponse(res);
  if (!res.body) {
    throw new ApiError(res.status, 50000, "服务端未返回事件流", res.headers.get("X-Request-ID"));
  }

  const stream = res.body
    .pipeThrough(new TextDecoderStream("utf-8", { fatal: true }))
    .pipeThrough(new EventSourceParserStream());
  const reader = stream.getReader();

  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      consume(value);
    }
  } catch (cause) {
    if (cause instanceof TypeError && /utf-8|decode/i.test(cause.message)) {
      throw new Error("服务端事件流包含非法 UTF-8", { cause });
    }
    throw cause;
  } finally {
    try {
      await reader.cancel();
    } catch {
      // 忽略底层流已关闭时的取消异常
    } finally {
      reader.releaseLock();
    }
  }
}

function dispatchRunEvent(event: string, data: Record<string, unknown>, handlers: StreamHandlers): void {
  switch (event) {
    case "progress":
      handlers.onProgress?.(data as unknown as ProgressEventData);
      break;
    case "thinking":
      handlers.onThinking?.(data as unknown as ThinkingEventData);
      break;
    case "message":
      handlers.onMessage?.(data as unknown as MessageEventData);
      break;
  }
}

interface StreamRunOptions {
  after?: string;
  onCursor?: (cursor: string) => void;
}

/** 订阅单次运行详情流；断连时仅按游标续订观察流，绝不重新提交运行。 */
export async function streamRun(
  runId: string,
  handlers: StreamHandlers,
  signal?: AbortSignal,
  options?: StreamRunOptions,
): Promise<void> {
  let cursor = options?.after ?? "0";
  let ended = false;
  let reconnectAttempt = 0;
  handlers.onOpen?.(runId);

  while (!ended) {
    signal?.throwIfAborted();
    try {
      await consumeSseResponse(
        `/api/v1/runs/${encodeURIComponent(runId)}/events?after=${encodeURIComponent(cursor)}`,
        (frame) => {
          reconnectAttempt = 0;
          const eventName = frame.event || "message";
          const data = parseSseJson(frame.data) as Record<string, unknown>;
          const nextCursor = typeof data.cursor === "string" ? data.cursor : undefined;

          if (eventName === "end") {
            ended = true;
            handlers.onEnd?.({
              status: data.status as RunEndEventData["status"],
              error: typeof data.error === "string" && data.error ? data.error : undefined,
              cursor: nextCursor,
            });
            return;
          }
          if (nextCursor !== undefined && cursor !== "0" && nextCursor <= cursor) {
            return;
          }
          dispatchRunEvent(eventName, data, handlers);
          if (nextCursor !== undefined) {
            cursor = nextCursor;
            options?.onCursor?.(cursor);
          }
        },
        signal,
      );
      if (!ended) throw new TypeError("事件连接已断开");
    } catch (error) {
      if (signal?.aborted || !isTransientSseError(error)) throw error;
      await waitReconnectDelay(reconnectAttempt, signal);
      reconnectAttempt += 1;
    }
  }
}

interface UserRunStreamHandlers {
  onSnapshot?: (data: UserRunSnapshotEvent) => void;
  onStatus?: (data: UserRunStatusEvent) => void;
}

/** 订阅当前用户的全局运行状态 SSE，支持短暂网络故障自动退避重连。 */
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
