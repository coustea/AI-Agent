// chatSession.ts 管理会话级草稿/消息状态、运行占用状态与后端事实消息转换。
import { extractCopyText, finalizeBlocks } from "@/lib/messageTimeline";
import type {
  ChatMessageItem,
  ComposerDraftBlock,
  ContextUsageSnapshot,
  Message,
  MessageBlock,
  MessageContentBlock,
  ToolStep,
  WorkspaceFile,
} from "@/types/api";

export const DRAFT_KEY = "__draft__";

let clientIdSeq = 0;

/** 生成会话内唯一的客户端临时消息 ID。 */
export function nextClientId(prefix: string): string {
  clientIdSeq += 1;
  return `${prefix}-${Date.now()}-${clientIdSeq}`;
}

/** 判断后端运行状态是否仍处于排队或执行中。 */
export function isActiveStatus(status: string): status is "queued" | "running" {
  return status === "queued" || status === "running";
}

export interface ActiveRunState {
  id: string | null;
  assistantClientId: string;
  ended: boolean;
  cancelRequested: boolean;
  restoreOnError?: ChatMessageItem;
}

export interface ConversationSession {
  messages: ChatMessageItem[];
  loaded: boolean;
  loadingMessages: boolean;
  activeRun: ActiveRunState | null;
  needsReload: boolean;
  outputs: WorkspaceFile[];
  loadingOutputs: boolean;
  outputsLoaded: boolean;
  newOutputPaths: Set<string>;
  outputError: string | null;
  draftBlocks: ComposerDraftBlock[];
  draftTurnId: number | null;
  contextUsage: ContextUsageSnapshot | null;
}

const INITIAL_EMPTY_TEXT_BLOCK: ComposerDraftBlock = Object.freeze({
  id: "text-initial",
  type: "text",
  text: "",
});
export const INITIAL_EMPTY_DRAFT_BLOCKS: ComposerDraftBlock[] = [INITIAL_EMPTY_TEXT_BLOCK];
Object.freeze(INITIAL_EMPTY_DRAFT_BLOCKS);

/** 创建使用统一不可变空草稿块的初始会话状态，确保首次渲染与首次更新操作同一块 ID。 */
export function createEmptySession(): ConversationSession {
  return {
    messages: [],
    loaded: false,
    loadingMessages: false,
    activeRun: null,
    needsReload: false,
    outputs: [],
    loadingOutputs: false,
    outputsLoaded: false,
    newOutputPaths: new Set(),
    outputError: null,
    draftBlocks: INITIAL_EMPTY_DRAFT_BLOCKS,
    draftTurnId: null,
    contextUsage: null,
  };
}

export const EMPTY_SESSION: ConversationSession = createEmptySession();

/** 读取当前激活会话或未建会话草稿桶，未初始化时统一回退到 EMPTY_SESSION。 */
export function getDraftSession(
  sessions: Record<string, ConversationSession>,
  activeId: string | null,
): ConversationSession {
  return sessions[activeId ?? DRAFT_KEY] ?? EMPTY_SESSION;
}

/** 不可变地更新指定会话分片，未初始化时基于与首次渲染一致的空草稿初始化，并保持会话间隔离。 */
export function applySessionUpdate(
  sessions: Record<string, ConversationSession>,
  key: string,
  updater: (prev: ConversationSession) => ConversationSession,
): Record<string, ConversationSession> {
  const base = sessions[key] ?? createEmptySession();
  const next = updater(base);
  if (next === base) return sessions;
  return { ...sessions, [key]: next };
}

/** 按附件发送位置与文本偏移把后端纯文本用户消息还原为交错内容块。 */
function userContentBlocks(msg: Message): MessageContentBlock[] {
  const refs = [...msg.attachments].sort((a, b) => a.block_index - b.block_index);
  if (refs.length === 0) {
    return msg.content ? [{ type: "text", text: msg.content }] : [];
  }
  const blocks: MessageContentBlock[] = [];
  let cursor = 0;
  for (const ref of refs) {
    const offset = Math.max(cursor, Math.min(msg.content.length, ref.text_offset));
    if (offset > cursor) {
      blocks.push({ type: "text", text: msg.content.slice(cursor, offset) });
    }
    blocks.push({
      type: ref.attachment.kind === "image" ? "image" : "file",
      attachment_id: ref.attachment.id,
      attachment: ref.attachment,
    });
    cursor = offset;
  }
  if (cursor < msg.content.length) {
    blocks.push({ type: "text", text: msg.content.slice(cursor) });
  }
  return blocks;
}

/** 将一轮内的助手/工具事实行重建为前端时间线块，并从 tool_calls 恢复账本参数。 */
function assistantTurnBlocks(rows: Message[]): MessageBlock[] {
  const blocks: MessageBlock[] = [];
  const stepsByCallId = new Map<string, ToolStep>();
  for (const row of rows) {
    if (row.role === "tool") {
      const step = stepsByCallId.get(row.tool_call_id);
      if (step) {
        step.result = row.content;
        step.status = row.status === "failed" || row.status === "cancelled"
          ? row.status
          : "completed";
      }
      continue;
    }
    if (row.thinking?.trim()) {
      blocks.push({ type: "thinking", text: row.thinking, streaming: false });
    }
    if (row.content.trim()) {
      blocks.push({ type: "text", text: row.content });
    }
    if (row.tool_calls.length > 0) {
      const steps: ToolStep[] = row.tool_calls.map((call) => {
        const step: ToolStep = {
          callId: call.id,
          agent: "tutor",
          name: call.name,
          args: call.args,
          status: "running",
        };
        stepsByCallId.set(call.id, step);
        return step;
      });
      const prev = blocks[blocks.length - 1];
      if (prev?.type === "tools") {
        prev.steps.push(...steps);
      } else {
        blocks.push({ type: "tools", steps });
      }
    }
  }
  return blocks;
}

/**
 * 将后端原始事实行按轮次转换为前端渲染模型：
 * user/assistant 共用 run 边界，tool 行合并进同轮助手账本；同 run_id 刷新时保留本地思考块。
 */
export function toClientMessages(
  rows: Message[],
  prevMessages?: ChatMessageItem[],
): ChatMessageItem[] {
  const prevByRunId = new Map<string, ChatMessageItem>();
  if (prevMessages) {
    for (const item of prevMessages) {
      if (item.role === "assistant" && item.run_id) {
        prevByRunId.set(item.run_id, item);
      }
    }
  }

  type TurnGroup = { turnId: number; user?: Message; rows: Message[] };
  const groups = new Map<number, TurnGroup>();
  for (const row of rows) {
    const group = groups.get(row.turn_id) ?? { turnId: row.turn_id, rows: [] };
    if (row.role === "user") group.user = row;
    else group.rows.push(row);
    groups.set(row.turn_id, group);
  }

  const items: ChatMessageItem[] = [];
  const ordered = [...groups.values()].sort((a, b) => a.turnId - b.turnId);
  for (const group of ordered) {
    const userRow = group.user;
    const turnRows = group.rows;
    if (userRow) {
      items.push({
        id: userRow.id,
        turn_id: userRow.turn_id,
        clientId: `msg-${userRow.id}`,
        role: "user",
        content: userRow.content,
        contentBlocks: userContentBlocks(userRow),
        status: userRow.status,
        run_id: userRow.run_id,
        created_at: userRow.created_at,
        localOnly: false,
      });
    }
    const assistantRows = turnRows.filter((row) => row.role === "assistant");
    const lastAssistant = assistantRows[assistantRows.length - 1];
    if (turnRows.length > 0) {
      const status = lastAssistant?.status ?? "completed";
      const blocks = finalizeBlocks(assistantTurnBlocks(turnRows), 0, { status });
      const runId = lastAssistant?.run_id || userRow?.run_id || "";
      const prev = runId ? prevByRunId.get(runId) : undefined;
      let mergedBlocks = blocks;
      const hasPersistedThinking = blocks.some((block) => block.type === "thinking");
      if (!hasPersistedThinking && prev?.blocks?.some((block) => block.type === "thinking")) {
        const thinkingBlocks = prev.blocks.filter((block) => block.type === "thinking");
        mergedBlocks = [...thinkingBlocks, ...blocks];
      }
      const content = extractCopyText(mergedBlocks, lastAssistant?.content ?? "");
      items.push({
        id: lastAssistant?.id ?? 0,
        turn_id: group.turnId,
        clientId: `msg-${lastAssistant?.id ?? `turn-${userRow?.id ?? "last"}`}`,
        role: "assistant",
        content,
        status,
        blocks: mergedBlocks,
        run_id: runId || undefined,
        created_at: lastAssistant?.created_at ?? userRow?.created_at ?? "",
        errorMessage:
          status === "cancelled" ? undefined : (lastAssistant?.run_error || prev?.errorMessage),
        errorCode:
          status === "cancelled" ? undefined : (lastAssistant?.run_error_code || prev?.errorCode),
        localOnly: false,
      });
    }
  }
  return items;
}

/** 将现有助手消息重置为新一轮 regenerate/resume 的流式占位态。 */
export function resetAssistantMessageForRun(
  msg: ChatMessageItem,
  runId?: string,
): ChatMessageItem {
  return {
    ...msg,
    id: 0,
    content: "",
    status: "streaming",
    blocks: [],
    ...(runId !== undefined ? { run_id: runId } : {}),
    errorMessage: undefined,
    progress: undefined,
    localOnly: false,
  };
}
