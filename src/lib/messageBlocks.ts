import type {
  Message,
  MessageBlock,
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
  if (msg.blocks && msg.blocks.length > 0) {
    const out: MessageBlock[] = [];
    for (const block of msg.blocks) {
      if (block.type === "text" && block.text) {
        out.push({ type: "text", text: block.text });
      } else if (block.type === "tools" && block.steps && block.steps.length > 0) {
        out.push({
          type: "tools",
          steps: block.steps.map((s) => ({
            callId: s.call_id,
            name: s.name,
            args: s.args,
            agent: s.agent,
            parentCallId: s.parent_call_id,
            result: s.result || undefined,
            status: s.status,
          })),
        });
      }
    }
    if (out.length > 0) return out;
  }
  return msg.content ? [{ type: "text" as const, text: msg.content }] : [];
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
    opts?.status === "cancelled" ? "cancelled" : opts?.status === "failed" ? "failed" : "completed";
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
