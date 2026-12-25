// sse.ts 基于 eventsource-parser 消费单进程运行 SSE 事件流，并按标准整数事件序号做最小断线续订。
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

const RECONNECT_DELAY_MS = 1000;

/** 解析单帧 SSE JSON；损坏载荷属于协议错误，不能当成空事件静默吞掉。 */
function parseSseJson(raw: string): unknown {
  try {
    return JSON.parse(raw);
  } catch {
    throw new Error("服务端返回了损坏的 SSE 数据");
  }
}

/** 仅网络断连与网关临时错误可重连，业务错误直接向上抛出。 */
function isTransientSseError(error: unknown): boolean {
  if (error instanceof TypeError) return true;
  return error instanceof ApiError && (error.status === 502 || error.status === 503 || error.status === 504);
}

/** 使用固定短延迟等待重连，支持 AbortSignal 立即中断。 */
async function waitReconnectDelay(signal?: AbortSignal): Promise<void> {
  await new Promise<void>((resolve, reject) => {
    const abort = () => {
      clearTimeout(timer);
      reject(signal?.reason);
    };
    const timer = setTimeout(() => {
      signal?.removeEventListener("abort", abort);
      resolve();
    }, RECONNECT_DELAY_MS);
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

/** 将运行事件名映射到对应处理器，未识别事件直接忽略。 */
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

/** 消费一条 SSE 流直到终态或取消；意外断开时从当前序号重新订阅活动通道。 */
async function streamWithReconnect(
  url: () => string,
  onFrame: (frame: EventSourceMessage) => void,
  isFinished: () => boolean,
  signal: AbortSignal | undefined,
  disconnectedMessage: string,
): Promise<void> {
  while (!isFinished()) {
    signal?.throwIfAborted();
    try {
      await consumeSseResponse(url(), onFrame, signal);
      if (!isFinished()) throw new TypeError(disconnectedMessage);
    } catch (error) {
      if (signal?.aborted || !isTransientSseError(error)) throw error;
      await waitReconnectDelay(signal);
    }
  }
}

/** 订阅单次运行事件；序号来自 SSE id，续订时从最后已接收序号之后读取，不重新提交运行。 */
export async function streamRun(
  runId: string,
  handlers: StreamHandlers,
  signal?: AbortSignal,
): Promise<void> {
  let lastSeq = 0;
  let ended = false;
  handlers.onOpen?.(runId);

  await streamWithReconnect(
    () => `/api/v1/runs/${encodeURIComponent(runId)}/events?after=${lastSeq}`,
    (frame) => {
      const eventName = frame.event || "message";
      let seq = lastSeq;
      if (frame.id !== undefined && frame.id !== "") {
        const parsed = Number(frame.id);
        if (Number.isInteger(parsed) && parsed >= 0) {
          // 断线重连时服务端按 after 过滤；这里只保留最小边界保护，防止边界帧重复追加文本。
          if (parsed <= lastSeq) return;
          seq = parsed;
        }
      }
      const data = parseSseJson(frame.data) as Record<string, unknown>;
      if (eventName === "end") {
        ended = true;
        lastSeq = seq;
        handlers.onEnd?.({
          status: data.status as RunEndEventData["status"],
          error: typeof data.error === "string" && data.error ? data.error : undefined,
          error_code:
            typeof data.error_code === "string" && data.error_code
              ? data.error_code
              : undefined,
        });
        return;
      }
      dispatchRunEvent(eventName, data, handlers);
      lastSeq = seq;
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

/** 订阅当前用户的全局运行状态 SSE，短暂网络故障时重新建立连接并接收新的活动快照。 */
export async function streamUserRunEvents(
  handlers: UserRunStreamHandlers,
  signal?: AbortSignal,
): Promise<void> {
  await streamWithReconnect(
    () => "/api/v1/runs/stream",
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
