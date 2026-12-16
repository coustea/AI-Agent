import { blocksFromApiMessage, extractCopyText } from "@/lib/messageTimeline";
import type { ChatMessageItem, ComposerDraftBlock, Message, RunAction, WorkspaceFile } from "@/types/api";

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
  action: RunAction;
  status: "queued" | "running";
  assistantClientId: string;
  userClientId?: string;
  lastCursor: number;
  doneReceived: boolean;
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

/** 将后端历史消息转换为前端渲染模型，补齐 elapsedMs，并在同 run_id 刷新时保留当轮本地思考过程。 */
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

  return rows.map((m) => {
    const { content, events: _events, elapsed_ms, ...rest } = m;
    let blocks = blocksFromApiMessage(m);
    const prev = m.run_id ? prevByRunId.get(m.run_id) : undefined;
    // 历史接口不落库深度思考正文；刚完成的同一 run 在刷新对账时保留本地思考块，避免完成瞬间闪烁消失。
    if (prev?.blocks && prev.blocks.some((b) => b.type === "thinking")) {
      const thinkingBlocks = prev.blocks.filter((b) => b.type === "thinking");
      blocks = [...thinkingBlocks, ...blocks];
    }
    return {
      ...rest,
      content: extractCopyText(content),
      contentBlocks: content,
      clientId: `msg-${m.id}`,
      blocks,
      usage: m.usage ?? prev?.usage,
      elapsedMs: elapsed_ms && elapsed_ms > 0 ? elapsed_ms : prev?.elapsedMs,
      errorMessage: m.status === "cancelled" ? undefined : m.error || undefined,
    };
  });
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
    elapsedMs: undefined,
    progress: undefined,
    localOnly: false,
  };
}
