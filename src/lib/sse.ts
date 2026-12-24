// sse.ts 基于 eventsource-parser 消费服务端 SSE 事件流，并提供指数退避断点重连。
import { EventSourceParserStream, type EventSourceMessage } from "eventsource-parser/stream";

import { ApiError, authHeaders, notifyUnauthorized, parseErrorResponse } from "@/lib/api";
import type {
  ContextUsageSnapshot,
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
  onContext?: (data: ContextUsageSnapshot) => void;
  onThinking?: (data: ThinkingEventData) => void;
  onMessage?: (data: MessageEventData) => void;
  onEnd?: (data: RunEndEventData) => void;
}

const MAX_RECONNECT_DELAY_MS = 15_000;

/** 将 Redis Stream ID 解析为数值时间与序号，避免按字符串比较时 1-9 > 1-10。 */
function parseStreamCursor(raw: string): readonly [bigint, bigint] | null {
  const value = raw.trim();
  if (!value) return null;
  const dash = value.indexOf("-");
  const timeText = dash < 0 ? value : value.slice(0, dash);
  const sequenceText = dash < 0 ? "0" : value.slice(dash + 1);
  // 只接受标准无符号整数段，拒绝额外分隔符或服务端损坏游标污染续订位置。
  if (!/^\d+$/.test(timeText) || !/^\d+$/.test(sequenceText)) return null;
  if (dash >= 0 && value.indexOf("-", dash + 1) >= 0) return null;
  return [BigInt(timeText), BigInt(sequenceText)] as const;
}

/** 规范化客户端游标；空值或非法值回退到流起点，避免把损坏游标发给服务端。 */
function normalizeStreamCursor(raw: string | undefined): string | null {
  if (raw === undefined) return null;
  const value = raw.trim();
  return parseStreamCursor(value) ? value : null;
}

/** 按数值比较两个有效游标：负数表示 left 更旧，0 表示重复，正数表示 left 更新。 */
function compareStreamCursor(left: string, right: string): number | null {
  const parsedLeft = parseStreamCursor(left);
  const parsedRight = parseStreamCursor(right);
  if (!parsedLeft || !parsedRight) return null;
  if (parsedLeft[0] !== parsedRight[0]) return parsedLeft[0] < parsedRight[0] ? -1 : 1;
  if (parsedLeft[1] !== parsedRight[1]) return parsedLeft[1] < parsedRight[1] ? -1 : 1;
  return 0;
}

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
    case "context":
      handlers.onContext?.(data as unknown as ContextUsageSnapshot);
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

/** 消费一条 SSE 流并按统一退避策略重连，直到 isFinished 为真或被取消。 */
async function streamWithReconnect(
  url: string | (() => string),
  onFrame: (frame: EventSourceMessage) => void,
  isFinished: () => boolean,
  signal: AbortSignal | undefined,
  disconnectedMessage: string,
): Promise<void> {
  let reconnectAttempt = 0;
  while (!isFinished()) {
    signal?.throwIfAborted();
    try {
      await consumeSseResponse(
        typeof url === "function" ? url() : url,
        (frame) => {
          reconnectAttempt = 0;
          onFrame(frame);
        },
        signal,
      );
      if (!isFinished()) throw new TypeError(disconnectedMessage);
    } catch (error) {
      if (signal?.aborted || !isTransientSseError(error)) throw error;
      await waitReconnectDelay(reconnectAttempt, signal);
      reconnectAttempt += 1;
    }
  }
}

/** 订阅单次运行详情流；断连时仅按游标续订观察流，绝不重新提交运行。 */
export async function streamRun(
  runId: string,
  handlers: StreamHandlers,
  signal?: AbortSignal,
  options?: StreamRunOptions,
): Promise<void> {
  let cursor = normalizeStreamCursor(options?.after) ?? "0";
  let ended = false;
  handlers.onOpen?.(runId);

  await streamWithReconnect(
    () => `/api/v1/runs/${encodeURIComponent(runId)}/events?after=${encodeURIComponent(cursor)}`,
    (frame) => {
      const eventName = frame.event || "message";
      const data = parseSseJson(frame.data) as Record<string, unknown>;
      const rawCursor = typeof data.cursor === "string" ? data.cursor : undefined;
      const nextCursor = normalizeStreamCursor(rawCursor);

      if (eventName === "end") {
        ended = true;
        handlers.onEnd?.({
          status: data.status as RunEndEventData["status"],
          error: typeof data.error === "string" && data.error ? data.error : undefined,
          error_code:
            typeof data.error_code === "string" && data.error_code
              ? data.error_code
              : undefined,
          cursor: rawCursor,
        });
        return;
      }
      // 服务端重复帧或旧帧按数值游标丢弃；缺失或损坏游标的事件仍转发但不推进续订位置。
      if (nextCursor !== null) {
        const order = compareStreamCursor(nextCursor, cursor);
        if (order !== null && order <= 0) return;
      }
      dispatchRunEvent(eventName, data, handlers);
      if (nextCursor !== null) {
        cursor = nextCursor;
        options?.onCursor?.(cursor);
      }
    },
    () => ended,
    signal,
    "事件连接已断开",
  );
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
  await streamWithReconnect(
    "/api/v1/runs/stream",
    (frame) => {
      const parsed = parseSseJson(frame.data);
      if (frame.event === "snapshot") {
        handlers.onSnapshot?.(parsed as UserRunSnapshotEvent);
      } else if (frame.event === "run_status") {
        handlers.onStatus?.(parsed as UserRunStatusEvent);
      }
    },
    () => Boolean(signal?.aborted),
    signal,
    "状态连接已断开",
  );
}
