// messageTimeline.ts 将 SSE 与历史消息块整理为消息时间线、工具步骤与任务计划快照。
import type {
  AttachmentBrief,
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

/** 按 Agent 和调用 ID 更新模型阶段等待进度；工具阶段由时间线账本单独维护。 */
export function updateProgress(
  current: Record<string, ProgressEventData> | undefined,
  event: ProgressEventData,
  now = Date.now(),
): Record<string, ProgressEventData> {
  if (event.phase !== "model") return current ?? {};
  const next = { ...current };
  const key = `${event.agent}:${event.parent_call_id ?? ""}:${event.call_id}`;
  if (event.state === "running") {
    next[key] = { ...event, startedAt: current?.[key]?.startedAt ?? now };
  } else {
    delete next[key];
  }
  return next;
}

/** 主 Agent 开始输出正文或思考后清除其模型等待占位，保留并行子代理进度。 */
export function clearTutorModelProgress(
  current: Record<string, ProgressEventData> | undefined,
): Record<string, ProgressEventData> | undefined {
  if (!current) return current;
  let changed = false;
  const next: Record<string, ProgressEventData> = {};
  for (const [key, item] of Object.entries(current)) {
    if (item.agent === "tutor" && item.phase === "model") {
      changed = true;
      continue;
    }
    next[key] = item;
  }
  return changed ? next : current;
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

/** 追加思考分片；同 call_id 的连续分片合并到当前思考块。 */
export function appendThinking(
  blocks: MessageBlock[],
  data: ThinkingEventData,
  now = Date.now(),
): MessageBlock[] {
  const text = data.text || "";
  if (!text) return blocks;
  const last = blocks[blocks.length - 1];
  if (last?.type === "thinking" && last.streaming && last.callId === data.call_id) {
    return [...blocks.slice(0, -1), { ...last, text: last.text + text }];
  }
  return [...blocks, { type: "thinking", text, callId: data.call_id, startedAt: now, streaming: true }];
}

/** 追加正文分片；先闭合未结束思考块，再按 call_id 合并连续正文。 */
export function appendText(
  blocks: MessageBlock[],
  data: MessageEventData,
  now = Date.now(),
): MessageBlock[] {
  const base = closeOpenThinking(blocks, now);
  const text = data.text || "";
  if (!text) return base;
  const last = base[base.length - 1];
  if (last?.type === "text" && last.callId === data.call_id) {
    return [...base.slice(0, -1), { ...last, text: last.text + text }];
  }
  return [...base, { type: "text", text, callId: data.call_id }];
}

/** 按调用标识更新工具时间线；重试原位更新，实时与历史共用。 */
export function updateTimelineProgress(
  blocks: MessageBlock[],
  data: ProgressEventData,
  now = Date.now(),
): MessageBlock[] {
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
      ...(data.args !== undefined ? { args: data.args } : {}),
      ...(data.result !== undefined ? { result: data.result } : {}),
      ...(data.exit_code !== undefined ? { exitCode: data.exit_code } : {}),
      ...(data.sources && { sources: data.sources }),
    };
    return base.map((item, idx) => (idx === i ? { type: "tools", steps } : item));
  }
  const step: ToolStep = {
    callId: data.call_id,
    agent: data.agent,
    parentCallId: data.parent_call_id,
    name: data.name,
    ...(data.args !== undefined ? { args: data.args } : {}),
    result: data.result,
    ...(data.exit_code !== undefined ? { exitCode: data.exit_code } : {}),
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
  opts?: { fallbackText?: string; status?: string },
): MessageBlock[] {
  const toolStatus: ToolStep["status"] =
    opts?.status === "cancelled" ? "cancelled"
      : opts?.status === "failed" || opts?.status === "interrupted" ? "failed" : "completed";
  const closed = closeOpenThinking(blocks, now).map((block) => {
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

export interface TodoEntry {
  content: string;
  status?: string;
}

/** 从 write_todos 工具参数中提取有效的任务条目列表。 */
export function extractTodosFromArgs(rawArgs?: Record<string, unknown>): TodoEntry[] | null {
  if (!rawArgs || !Array.isArray(rawArgs.todos)) return null;
  const rows: TodoEntry[] = [];
  for (const item of rawArgs.todos) {
    if (!item || typeof item !== "object") continue;
    const rec = item as Record<string, unknown>;
    const content = typeof rec.content === "string" ? rec.content.trim() : "";
    if (!content) continue;
    rows.push({
      content,
      status: typeof rec.status === "string" ? rec.status.trim() : undefined,
    });
  }
  return rows.length > 0 ? rows : null;
}

/** 扫描整轮消息时间线，聚合最后一次有效 write_todos 快照。 */
export function extractLatestTodos(blocks: ReadonlyArray<MessageBlock>): TodoEntry[] | null {
  let latest: TodoEntry[] | null = null;
  for (const block of blocks) {
    if (block.type !== "tools") continue;
    for (const step of block.steps) {
      if (step.name !== "write_todos") continue;
      const parsed = extractTodosFromArgs(step.args);
      if (parsed) latest = parsed;
    }
  }
  return latest;
}

/** 提取思考过程首句有效摘要，供折叠态单行预览使用。 */
export function summarizeThinkingPreview(text: string, maxChars = 54): string {
  const cleaned = text
    .replace(/```[\s\S]*?```/g, " ")
    .replace(/[#>*_`]/g, "")
    .replace(/\s+/g, " ")
    .trim();
  if (!cleaned) return "";
  const firstBreak = cleaned.search(/[。！？\n]/);
  const firstSentence = firstBreak >= 4 ? cleaned.slice(0, firstBreak + 1) : cleaned;
  if (firstSentence.length <= maxChars) return firstSentence;
  return `${firstSentence.slice(0, maxChars).trimEnd()}…`;
}
