import type {
  Attachment,
  ComposerDraftBlock,
  InputContentBlock,
  Message,
  MessageBlock,
  MessageContentBlock,
  MessageEventData,
  ProgressEventData,
  ThinkingEventData,
  ToolStep,
} from "@/types/api";

let draftBlockSeq = 0;

function nextDraftBlockId(prefix: "text" | "att"): string {
  draftBlockSeq += 1;
  return `${prefix}-${draftBlockSeq}`;
}

/** 创建单个可编辑文字块。 */
export function createTextDraftBlock(text = ""): ComposerDraftBlock {
  return { id: nextDraftBlockId("text"), type: "text", text };
}

/** 创建默认空草稿块序列（单段空文本）。 */
export function createEmptyDraftBlocks(): ComposerDraftBlock[] {
  return [createTextDraftBlock("")];
}

/** 按指定纯文本初始化草稿块序列。 */
export function createDraftFromText(text: string): ComposerDraftBlock[] {
  return [createTextDraftBlock(text)];
}

/** 将后端/乐观消息的有序内容块还原为可编辑草稿块（用于失败重发）。 */
export function draftBlocksFromUserContent(
  contentBlocks?: MessageContentBlock[],
  fallbackText = "",
): ComposerDraftBlock[] {
  if (!contentBlocks || contentBlocks.length === 0) {
    return createDraftFromText(fallbackText);
  }
  const blocks: ComposerDraftBlock[] = [];
  for (const block of contentBlocks) {
    if (block.type === "text") {
      blocks.push(createTextDraftBlock(block.text));
    } else if (block.attachment) {
      blocks.push({
        id: nextDraftBlockId("att"),
        type: block.attachment.kind === "image" ? "image" : "file",
        attachment: block.attachment,
      });
    }
  }
  if (blocks.length === 0 || blocks[blocks.length - 1].type !== "text") {
    blocks.push(createTextDraftBlock(""));
  }
  return blocks;
}

/** 规范化草稿块：保证至少有一个末尾可编辑文字块，且不会出现相邻的两个文字块。 */
function normalizeDraftBlocks(blocks: ComposerDraftBlock[]): ComposerDraftBlock[] {
  const merged: ComposerDraftBlock[] = [];
  for (const block of blocks) {
    const prev = merged[merged.length - 1];
    if (block.type === "text" && prev?.type === "text") {
      const joined =
        prev.text && block.text
          ? `${prev.text}\n${block.text}`
          : prev.text || block.text;
      merged[merged.length - 1] = { ...prev, text: joined };
    } else {
      merged.push(block);
    }
  }
  if (merged.length === 0 || merged[merged.length - 1].type !== "text") {
    merged.push(createTextDraftBlock(""));
  }
  return merged;
}

export interface DraftCursorTarget {
  blockId: string;
  selectionStart: number;
  selectionEnd: number;
}

/**
 * 在当前光标位置或草稿末尾插入附件块，保留图文交错顺序并支持重复引用同一附件。
 */
export function insertAttachmentIntoDraft(
  blocks: ComposerDraftBlock[],
  attachment: Attachment,
  target?: DraftCursorTarget | null,
): { blocks: ComposerDraftBlock[]; focusBlockId: string } {
  const attBlock: ComposerDraftBlock = {
    id: nextDraftBlockId("att"),
    type: attachment.kind === "image" ? "image" : "file",
    attachment,
  };
  const source = blocks.length > 0 ? blocks : createEmptyDraftBlocks();
  const targetIdx = target
    ? source.findIndex((b) => b.id === target.blockId && b.type === "text")
    : -1;

  if (targetIdx >= 0) {
    const current = source[targetIdx];
    if (current.type === "text") {
      const start = Math.max(0, Math.min(target!.selectionStart, current.text.length));
      const end = Math.max(start, Math.min(target!.selectionEnd, current.text.length));
      const before = current.text.slice(0, start);
      const after = current.text.slice(end);
      const replacement: ComposerDraftBlock[] = [];
      if (before.length > 0) {
        replacement.push({ ...current, text: before });
      }
      replacement.push(attBlock);
      const trailingText = createTextDraftBlock(after);
      replacement.push(trailingText);
      const next = [
        ...source.slice(0, targetIdx),
        ...replacement,
        ...source.slice(targetIdx + 1),
      ];
      return { blocks: normalizeDraftBlocks(next), focusBlockId: trailingText.id };
    }
  }

  // 未指定光标位置时追加在最后一段非空文字之后、末尾空占位文字之前。
  const next = [...source];
  const last = next[next.length - 1];
  if (last?.type === "text" && last.text.length === 0) {
    next.splice(next.length - 1, 0, attBlock);
    return { blocks: normalizeDraftBlocks(next), focusBlockId: last.id };
  }
  const trailingText = createTextDraftBlock("");
  next.push(attBlock, trailingText);
  return { blocks: normalizeDraftBlocks(next), focusBlockId: trailingText.id };
}

/** 更新草稿中指定文字块的内容。 */
export function updateDraftTextBlock(
  blocks: ComposerDraftBlock[],
  blockId: string,
  text: string,
): ComposerDraftBlock[] {
  let changed = false;
  const next = blocks.map((b) => {
    if (b.id !== blockId || b.type !== "text" || b.text === text) return b;
    changed = true;
    return { ...b, text };
  });
  return changed ? next : blocks;
}

/** 按块 ID 移除指定附件，不影响同一附件在消息中的其他引用，并合并相邻文字块。 */
export function removeDraftBlock(
  blocks: ComposerDraftBlock[],
  blockId: string,
): ComposerDraftBlock[] {
  const filtered = blocks.filter((b) => b.id !== blockId);
  if (filtered.length === blocks.length) return blocks;
  return normalizeDraftBlocks(filtered);
}

/** 将草稿中的附件块向前或向后移动一个位置，保持 DOM 顺序与发送顺序一致。 */
export function moveDraftBlock(
  blocks: ComposerDraftBlock[],
  blockId: string,
  direction: -1 | 1,
): ComposerDraftBlock[] {
  const idx = blocks.findIndex((b) => b.id === blockId);
  if (idx < 0) return blocks;
  const targetIdx = idx + direction;
  if (targetIdx < 0 || targetIdx >= blocks.length) return blocks;
  const target = blocks[targetIdx];
  // 跳过末尾空占位文字块，避免下移到无意义的空框之后。
  if (
    direction === 1 &&
    targetIdx === blocks.length - 1 &&
    target.type === "text" &&
    target.text.length === 0
  ) {
    return blocks;
  }
  const next = [...blocks];
  const [moved] = next.splice(idx, 1);
  next.splice(targetIdx, 0, moved);
  return normalizeDraftBlocks(next);
}

/** 统计草稿中所有文字块的总字符长度。 */
export function draftTextLength(blocks: ComposerDraftBlock[]): number {
  return blocks.reduce((sum, b) => (b.type === "text" ? sum + b.text.length : sum), 0);
}

/** 提取草稿中去重后的附件 ID 集合。 */
export function draftUniqueAttachmentIds(blocks: ComposerDraftBlock[]): Set<string> {
  const ids = new Set<string>();
  for (const b of blocks) {
    if (b.type !== "text") ids.add(b.attachment.id);
  }
  return ids;
}

/** 按精确编辑顺序序列化为后端 `POST /runs` 所需的 `InputContentBlock[]`。 */
export function buildInputContentBlocks(blocks: ComposerDraftBlock[]): InputContentBlock[] {
  const result: InputContentBlock[] = [];
  for (const block of blocks) {
    if (block.type === "text") {
      const trimmed = block.text.trim();
      if (trimmed) {
        result.push({ type: "text", text: trimmed });
      }
    } else {
      result.push({
        type: block.attachment.kind === "image" ? "image" : "file",
        attachment_id: block.attachment.id,
      });
    }
  }
  return result;
}

/** 按精确编辑顺序生成乐观展示用的 `MessageContentBlock[]`，与服务端历史结构一致。 */
export function buildOptimisticUserContent(blocks: ComposerDraftBlock[]): MessageContentBlock[] {
  const result: MessageContentBlock[] = [];
  for (const block of blocks) {
    if (block.type === "text") {
      const trimmed = block.text.trim();
      if (trimmed) {
        result.push({ type: "text", text: trimmed });
      }
    } else {
      const att = block.attachment;
      result.push({
        type: att.kind === "image" ? "image" : "file",
        attachment_id: att.id,
        attachment: {
          id: att.id,
          filename: att.filename,
          kind: att.kind,
          mime: att.mime,
          size: att.size,
          download_url: att.download_url,
        },
      });
    }
  }
  return result;
}

/** 判断草稿是否包含可发送的非空文字或附件块。 */
export function hasDraftContent(blocks: ComposerDraftBlock[]): boolean {
  return buildInputContentBlocks(blocks).length > 0;
}

/** 从用户有序内容块中提取纯文本，供复制提问与降级展示使用。 */
export function extractUserCopyText(
  contentBlocks?: MessageContentBlock[],
  fallback = "",
): string {
  if (!contentBlocks || contentBlocks.length === 0) return fallback;
  const parts = contentBlocks
    .filter((b): b is { type: "text"; text: string } => b.type === "text" && Boolean(b.text.trim()))
    .map((b) => b.text.trim());
  return parts.length > 0 ? parts.join("\n\n") : fallback;
}

const AGENT_LABELS: Record<string, string> = {
  explorer: "Explorer",
  worker: "Worker",
};

/** 映射子代理标识为可读标签。 */
export function formatAgentLabel(agent: string): string {
  return AGENT_LABELS[agent] ?? agent;
}

/** 按 Agent 和调用 ID 更新非工具阶段进度（工具阶段由 ToolExecutionLedger 统一展示）。 */
export function updateProgress(
  current: Record<string, ProgressEventData> | undefined,
  event: ProgressEventData,
  now = Date.now(),
): Record<string, ProgressEventData> {
  if (event.phase === "tool") return current ?? {};
  const next = { ...current };
  const key = `${event.agent}:${event.parent_call_id ?? ""}:${event.call_id}`;
  if (event.state === "running") {
    next[key] = { ...event, startedAt: current?.[key]?.startedAt ?? now };
  } else {
    delete next[key];
  }
  return next;
}

/** 主 Agent 收到对应调用的思考或正文分片后，清除其“等待模型响应”占位状态，保留子代理及其他阶段进度。 */
export function clearModelProgress(
  current: Record<string, ProgressEventData> | undefined,
  callId: string | undefined,
): Record<string, ProgressEventData> | undefined {
  if (!current || !callId) return current;
  const key = `tutor::${callId}`;
  if (current[key]?.phase !== "model") return current;
  const next = { ...current };
  delete next[key];
  return next;
}

/**
 * 将后端返回的历史消息还原为前端有序时间线块（历史不含思考过程）。
 */
export function blocksFromApiMessage(msg: Message): MessageBlock[] {
  if (msg.role !== "assistant") return [];
  let blocks: MessageBlock[] = [];
  for (const event of msg.events) {
    blocks = event.name === "message"
      ? appendText(blocks, event.data, 0)
      : updateTool(blocks, event.data, 0);
  }
  return finalizeBlocks(blocks, 0, {
    status: msg.status,
    fallbackText: msg.content.filter(block => block.type === "text").map(block => block.text).join(""),
  });
}

/**
 * 闭合时间线中所有仍在流式输出中的思考块，并结算其各自耗时。
 */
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

/**
 * 追加思考分片；遇到同一步重试 reset 时仅撤回末尾未提交思考块，不波及前序块。
 */
export function appendThinking(
  blocks: MessageBlock[],
  data: ThinkingEventData,
  now = Date.now(),
): MessageBlock[] {
  const text = data.text || "";
  if (data.reset) {
    const next = blocks.filter(b => !(b.type === "thinking" && b.callId === data.call_id));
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

/**
 * 追加正文分片；先闭合未结束思考块，遇到同一步重试 reset 时仅撤回末尾未提交正文块。
 */
export function appendText(
  blocks: MessageBlock[],
  data: MessageEventData,
  now = Date.now(),
): MessageBlock[] {
  const base = closeOpenThinking(blocks, now);
  const text = data.text || "";
  if (data.reset) {
    const next = base.filter(b => !(b.type === "text" && b.callId === data.call_id));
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

/** 以唯一调用标识更新工具生命周期；实时与历史使用相同状态和结构化参数。 */
export function updateTool(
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

/**
 * 结束流式轮次，按轮次结果收尾未返回的工具，保留已有内容并闭合思考块。
 */
export function finalizeBlocks(
  blocks: MessageBlock[],
  now = Date.now(),
  opts?: { thinkingMs?: number; fallbackText?: string; status?: string },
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

/**
 * 汇总消息内全部正文块供「复制回答」使用。
 */
export function extractCopyText(
  blocks?: MessageBlock[],
  fallbackContent = "",
): string {
  if (!blocks || blocks.length === 0) return fallbackContent;
  const parts = blocks
    .filter((b): b is { type: "text"; text: string } => b.type === "text" && Boolean(b.text.trim()))
    .map((b) => b.text.trim());
  return parts.length > 0 ? parts.join("\n\n") : fallbackContent;
}
