import type {
  AttachmentBrief,
  Message,
  MessageBlock,
  MessageContentBlock,
  MessageEventData,
  ProgressEventData,
  ThinkingEventData,
  ToolStep,
} from "@/types/api";

const AGENT_LABELS: Record<string, string> = {
  explorer: "Explorer",
  worker: "Worker",
};

/** 映射子代理标识为可读标签。 */
export function formatAgentLabel(agent: string): string {
  return AGENT_LABELS[agent] ?? agent;
}

/** 判断消息状态是否属于可断点续跑的未完成终态（统一替代各处重复判断）。 */
export function isIncompleteStatus(status: string): boolean {
  return status === "failed" || status === "interrupted" || status === "cancelled";
}

type UserRenderSegment =
  | { kind: "text"; text: string }
  | { kind: "attachments"; items: Array<{ type: "image" | "file"; attachment: AttachmentBrief }> };

/** 将用户多模态内容块归组为连续文本段与相邻附件组，供消息气泡直接渲染。 */
export function groupUserContentBlocks(blocks: MessageContentBlock[]): UserRenderSegment[] {
  const segments: UserRenderSegment[] = [];
  for (const block of blocks) {
    if (block.type === "text") {
      if (block.text) segments.push({ kind: "text", text: block.text });
    } else if (block.attachment) {
      const prev = segments[segments.length - 1];
      if (prev?.kind === "attachments") {
        prev.items.push({ type: block.type, attachment: block.attachment });
      } else {
        segments.push({
          kind: "attachments",
          items: [{ type: block.type, attachment: block.attachment }],
        });
      }
    }
  }
  return segments;
}

/**
 * 按 Agent 和调用 ID 更新非工具阶段进度：
 * - `running` 记录或更新阶段详情；
 * - `prepare` 完成且携带断点恢复说明（`detail`）时保留展示，直至模型输出或工具开始后再自动清除。
 */
export function updateProgress(
  current: Record<string, ProgressEventData> | undefined,
  event: ProgressEventData,
  now = Date.now(),
): Record<string, ProgressEventData> {
  if (event.phase === "tool" || event.phase === "summary") return current ?? {};
  const next = { ...current };
  const key = `${event.agent}:${event.parent_call_id ?? ""}:${event.call_id}`;
  if (event.state === "running") {
    // 真实模型阶段启动后，若此前保留了已完成 prepare 提示则保留直至首包分片到达。
    next[key] = { ...event, startedAt: current?.[key]?.startedAt ?? now };
  } else if (event.phase === "prepare" && event.state === "completed" && event.detail?.trim()) {
    next[key] = { ...event, startedAt: current?.[key]?.startedAt ?? now };
  } else {
    delete next[key];
  }
  return next;
}

/** 清除主 Agent 已出字调用的“等待模型响应”占位与已完成 prepare 提示，保留子代理进度。 */
export function clearModelProgress(
  current: Record<string, ProgressEventData> | undefined,
  callId: string | undefined,
): Record<string, ProgressEventData> | undefined {
  if (!current) return current;
  let changed = false;
  const next: Record<string, ProgressEventData> = {};
  const modelKey = callId ? `tutor::${callId}` : "";
  for (const [key, item] of Object.entries(current)) {
    if (key === modelKey && item.phase === "model") {
      changed = true;
      continue;
    }
    if (item.phase === "prepare" && item.state !== "running") {
      changed = true;
      continue;
    }
    next[key] = item;
  }
  return changed ? next : current;
}

/** 将后端返回的历史消息还原为前端有序时间线块（历史不含思考过程）。 */
export function blocksFromApiMessage(msg: Message): MessageBlock[] {
  if (msg.role !== "assistant") return [];
  let blocks: MessageBlock[] = [];
  for (const event of msg.events) {
    blocks = event.name === "message"
      ? appendText(blocks, event.data, 0)
      : updateTimelineProgress(blocks, event.data, 0);
  }
  return finalizeBlocks(blocks, 0, {
    status: msg.status,
    fallbackText: msg.content.filter((block) => block.type === "text").map((block) => block.text).join(""),
  });
}

/** 闭合时间线中所有仍在流式输出中的思考块，并结算其各自耗时。 */
export function closeOpenThinking(
  blocks: MessageBlock[],
  now = Date.now(),
): MessageBlock[] {
  let changed = false;
  const next = blocks.map((block) => {
    if (block.type !== "thinking" || !block.streaming) return block;
    changed = true;
    const elapsedMs =
      block.startedAt !== undefined
        ? Math.max(0, now - block.startedAt)
        : block.elapsedMs;
    return { ...block, streaming: false, elapsedMs };
  });
  return changed ? next : blocks;
}

/** 追加思考分片；遇到同一步重试 reset 时仅撤回同 call_id 的旧思考块。 */
export function appendThinking(
  blocks: MessageBlock[],
  data: ThinkingEventData,
  now = Date.now(),
): MessageBlock[] {
  const text = data.text || "";
  if (data.reset) {
    const next = blocks.filter((b) => !(b.type === "thinking" && b.callId === data.call_id));
    if (text) {
      next.push({ type: "thinking", text, callId: data.call_id, startedAt: now, streaming: true });
    }
    return next;
  }

  if (!text) return blocks;
  const last = blocks[blocks.length - 1];
  if (last?.type === "thinking" && last.streaming && last.callId === data.call_id) {
    return [...blocks.slice(0, -1), { ...last, text: last.text + text }];
  }
  return [...blocks, { type: "thinking", text, callId: data.call_id, startedAt: now, streaming: true }];
}

/** 追加正文分片；先闭合未结束思考块，遇到同一步重试 reset 时仅撤回同 call_id 的旧正文块。 */
export function appendText(
  blocks: MessageBlock[],
  data: MessageEventData,
  now = Date.now(),
): MessageBlock[] {
  const base = closeOpenThinking(blocks, now);
  const text = data.text || "";
  if (data.reset) {
    const next = base.filter((b) => !(b.type === "text" && b.callId === data.call_id));
    if (text) {
      next.push({ type: "text", text, callId: data.call_id });
    }
    return next;
  }

  if (!text) return base;
  const last = base[base.length - 1];
  if (last?.type === "text" && last.callId === data.call_id) {
    return [...base.slice(0, -1), { ...last, text: last.text + text }];
  }
  return [...base, { type: "text", text, callId: data.call_id }];
}

/** 按调用标识更新工具或压缩时间线；重试原位更新，实时与历史共用。 */
export function updateTimelineProgress(
  blocks: MessageBlock[],
  data: ProgressEventData,
  now = Date.now(),
): MessageBlock[] {
  if (data.phase === "summary") {
    const base = closeOpenThinking(blocks, now);
    const index = base.findIndex((block) => block.type === "compaction"
      && block.progress.call_id === data.call_id && block.progress.agent === data.agent);
    const previous = index >= 0 ? base[index] : undefined;
    const previousStart = previous?.type === "compaction" ? previous.progress.startedAt : undefined;
    const progress = {
      ...(previous?.type === "compaction" ? previous.progress : {}),
      ...data,
      startedAt: Math.min(previousStart ?? now, now - data.elapsed_ms),
    };
    const block: MessageBlock = { type: "compaction", progress };
    return index < 0 ? [...base, block] : base.map((item, idx) => idx === index ? block : item);
  }
  if (data.phase !== "tool") return blocks;
  const base = closeOpenThinking(blocks, now);
  for (let i = 0; i < base.length; i += 1) {
    const block = base[i];
    if (block.type !== "tools") continue;
    const index = block.steps.findIndex(
      (s) =>
        s.callId === data.call_id &&
        s.agent === data.agent &&
        (s.parentCallId ?? null) === (data.parent_call_id ?? null),
    );
    if (index < 0) continue;
    const steps = [...block.steps];
    steps[index] = {
      ...steps[index],
      status: data.state,
      elapsedMs: data.elapsed_ms,
      ...(data.result !== undefined ? { result: data.result } : {}),
      ...(data.sources && { sources: data.sources }),
    };
    return base.map((item, idx) => (idx === i ? { type: "tools", steps } : item));
  }
  const step: ToolStep = {
    callId: data.call_id,
    agent: data.agent,
    parentCallId: data.parent_call_id,
    name: data.name,
    args: data.args,
    result: data.result,
    sources: data.sources,
    startedAt: data.state === "running" ? now : undefined,
    status: data.state,
    elapsedMs: data.elapsed_ms,
  };
  const last = base[base.length - 1];
  return last?.type === "tools"
    ? [...base.slice(0, -1), { type: "tools", steps: [...last.steps, step] }]
    : [...base, { type: "tools", steps: [step] }];
}

/** 结束流式轮次，按轮次结果收尾未返回的工具，保留已有内容并闭合思考块。 */
export function finalizeBlocks(
  blocks: MessageBlock[],
  now = Date.now(),
  opts?: { thinkingMs?: number; fallbackText?: string; status?: string },
): MessageBlock[] {
  const toolStatus: ToolStep["status"] =
    opts?.status === "cancelled" ? "cancelled"
      : opts?.status === "failed" || opts?.status === "interrupted" ? "failed" : "completed";
  const closed = closeOpenThinking(blocks, now).map((block) => {
    if (block.type === "compaction" && block.progress.state === "running") {
      return {
        ...block,
        progress: { ...block.progress, state: opts?.status === "cancelled" ? "cancelled" as const : "failed" as const },
      };
    }
    if (block.type !== "tools") return block;
    const hasRunning = block.steps.some((s) => s.status === "running");
    if (!hasRunning) return block;
    return {
      type: "tools" as const,
      steps: block.steps.map((s) =>
        s.status === "running" ? { ...s, status: toolStatus } : s,
      ),
    };
  });

  if (opts?.thinkingMs && opts.thinkingMs > 0) {
    const thinkingIndices = closed.reduce<number[]>((acc, b, idx) => {
      if (b.type === "thinking") acc.push(idx);
      return acc;
    }, []);
    if (thinkingIndices.length === 1) {
      const idx = thinkingIndices[0];
      const block = closed[idx];
      if (block.type === "thinking" && (!block.elapsedMs || block.elapsedMs === 0)) {
        closed[idx] = { ...block, elapsedMs: opts.thinkingMs };
      }
    }
  }

  if (closed.length === 0 && opts?.fallbackText) {
    return [{ type: "text", text: opts.fallbackText }];
  }
  return closed;
}

/** 汇总有序消息块中的全部正文文本，供复制提问/回答及降级展示共用。 */
export function extractCopyText(
  blocks?: ReadonlyArray<MessageBlock | MessageContentBlock>,
  fallbackContent = "",
): string {
  if (!blocks || blocks.length === 0) return fallbackContent;
  const parts = blocks
    .filter((b): b is { type: "text"; text: string } => b.type === "text" && Boolean(b.text.trim()))
    .map((b) => b.text.trim());
  return parts.length > 0 ? parts.join("\n\n") : fallbackContent;
}
