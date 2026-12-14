import { useCallback, useEffect, useRef, useState } from "react";
import { toast } from "sonner";

import { api, ApiError } from "@/lib/api";
import {
  appendText,
  appendThinking,
  blocksFromApiMessage,
  buildInputContentBlocks,
  buildOptimisticUserContent,
  clearModelProgress,
  closeOpenThinking,
  createDraftFromText,
  createEmptyDraftBlocks,
  draftBlocksFromUserContent,
  extractCopyText,
  extractUserCopyText,
  finalizeBlocks,
  hasDraftContent,
  insertAttachmentIntoDraft,
  updateProgress,
  updateTool,
  type DraftCursorTarget,
} from "@/lib/messageBlocks";
import { streamRun, streamUserRunEvents } from "@/lib/sse";
import type {
  ActiveRunBrief,
  Attachment,
  ChatMessageItem,
  ComposerDraftBlock,
  ContextEventData,
  Conversation,
  Message,
  MessageEventData,
  ThinkingEventData,
  UserRunSnapshotEvent,
  UserRunStatusEvent,
  WorkspaceFile,
} from "@/types/api";

export const DRAFT_KEY = "__draft__";
const THINKING_STORAGE_KEY = "mentorly_enable_thinking";

let clientIdSeq = 0;
function nextClientId(prefix: string): string {
  clientIdSeq += 1;
  return `${prefix}-${Date.now()}-${clientIdSeq}`;
}

function toClientMessages(rows: Message[]): ChatMessageItem[] {
  return rows.map((m) => {
    const { content, events: _events, ...rest } = m;
    return {
      ...rest,
      content: extractUserCopyText(content),
      contentBlocks: content,
      attachments: content.flatMap((b) => (b.type === "text" || !b.attachment ? [] : [b.attachment])),
      clientId: `msg-${m.id}`,
      blocks: blocksFromApiMessage(m),
      cachedTokens: m.usage?.cached_tokens ?? undefined,
      modelCalls: m.usage?.model_calls ?? undefined,
      errorMessage: m.status === "cancelled" ? undefined : m.error || undefined,
      retryable: m.role === "assistant" && (m.status === "failed" || m.status === "interrupted"),
    };
  });
}

function readInitialThinking(): boolean {
  try {
    return localStorage.getItem(THINKING_STORAGE_KEY) === "true";
  } catch {
    return false;
  }
}

function isActiveStatus(status: string): status is "queued" | "running" {
  return status === "queued" || status === "running";
}

interface ActiveRunState {
  id: string | null;
  action: "send" | "regenerate";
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
const INITIAL_EMPTY_DRAFT_BLOCKS: ComposerDraftBlock[] = [INITIAL_EMPTY_TEXT_BLOCK];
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

export function useChat() {
  const [conversations, setConversations] = useState<Conversation[]>([]);
  const [loadingConversations, setLoadingConversations] = useState(true);
  const [activeId, setActiveId] = useState<string | null>(null);
  const [sessions, setSessions] = useState<Record<string, ConversationSession>>({});
  const [enableThinking, setEnableThinkingState] = useState<boolean>(readInitialThinking);

  const sessionsRef = useRef<Record<string, ConversationSession>>({});
  const activeIdRef = useRef<string | null>(null);
  const conversationsRef = useRef<Conversation[]>([]);
  const enableThinkingRef = useRef<boolean>(enableThinking);

  const detailAbortRef = useRef<{ convId: string; runId: string; ctrl: AbortController } | null>(null);
  const loadAbortRef = useRef<AbortController | null>(null);
  const outputsAbortRef = useRef<AbortController | null>(null);

  activeIdRef.current = activeId;
  conversationsRef.current = conversations;
  enableThinkingRef.current = enableThinking;

  const updateSession = useCallback(
    (key: string, updater: (prev: ConversationSession) => ConversationSession) => {
      const merged = applySessionUpdate(sessionsRef.current, key, updater);
      if (merged === sessionsRef.current) return;
      sessionsRef.current = merged;
      setSessions(merged);
    },
    [],
  );

  const setConversationActiveRun = useCallback(
    (convId: string, activeRun: ActiveRunBrief | null, title?: string) => {
      setConversations((prev) => {
        let changed = false;
        const next = prev.map((c) => {
          if (c.id !== convId) return c;
          const nextTitle = title ?? c.title;
          if (
            c.active_run?.id === activeRun?.id &&
            c.active_run?.status === activeRun?.status &&
            c.active_run?.action === activeRun?.action &&
            c.title === nextTitle
          ) {
            return c;
          }
          changed = true;
          return { ...c, active_run: activeRun, title: nextTitle };
        });
        if (!changed) return prev;
        conversationsRef.current = next;
        return next;
      });
    },
    [],
  );

  const setEnableThinking = useCallback((next: boolean | ((prev: boolean) => boolean)) => {
    setEnableThinkingState((prev) => {
      const resolved = typeof next === "function" ? next(prev) : next;
      try {
        localStorage.setItem(THINKING_STORAGE_KEY, String(resolved));
      } catch {
        // 浏览器禁用本地存储时仅保持内存态。
      }
      return resolved;
    });
  }, []);

  const abortDetailStream = useCallback(() => {
    detailAbortRef.current?.ctrl.abort();
    detailAbortRef.current = null;
  }, []);

  const refreshOutputs = useCallback(
    async (conversationId = activeIdRef.current, markNew = false): Promise<void> => {
      if (!conversationId || activeIdRef.current !== conversationId) return;
      outputsAbortRef.current?.abort();
      const ctrl = new AbortController();
      outputsAbortRef.current = ctrl;
      updateSession(conversationId, (s) => ({
        ...s,
        loadingOutputs: true,
        outputError: null,
      }));
      try {
        const rows = (await api.listOutputs(conversationId, ctrl.signal)) ?? [];
        if (ctrl.signal.aborted) return;
        updateSession(conversationId, (s) => {
          const known = new Set(s.outputs.map((item) => item.path));
          let nextNew = s.newOutputPaths;
          if (markNew && s.outputsLoaded) {
            const added = rows.filter((item) => !known.has(item.path)).map((item) => item.path);
            if (added.length) nextNew = new Set([...s.newOutputPaths, ...added]);
          }
          return {
            ...s,
            outputs: rows,
            outputsLoaded: true,
            newOutputPaths: nextNew,
            outputError: null,
          };
        });
      } catch (err) {
        if (!ctrl.signal.aborted) {
          updateSession(conversationId, (s) => ({
            ...s,
            outputError: err instanceof Error ? err.message : "加载产物失败",
          }));
        }
      } finally {
        if (outputsAbortRef.current === ctrl) {
          outputsAbortRef.current = null;
          updateSession(conversationId, (s) => ({ ...s, loadingOutputs: false }));
        }
      }
    },
    [updateSession],
  );

  const loadConversations = useCallback(async (selectFirstIfEmpty = false) => {
    try {
      const list = (await api.listConversations(50)) ?? [];
      conversationsRef.current = list;
      setConversations(list);
      return list;
    } catch (err) {
      if (selectFirstIfEmpty) {
        toast.error(err instanceof Error ? err.message : "加载会话列表失败");
      }
      return null;
    } finally {
      setLoadingConversations(false);
    }
  }, []);

  const attachDetailStreamRef = useRef<(convId: string, runId: string) => Promise<void>>(
    async () => undefined,
  );

  const prepareAndAttachRemoteRun = useCallback(
    (convId: string, brief: ActiveRunBrief) => {
      const existing = sessionsRef.current[convId]?.activeRun;
      if (existing) {
        if (existing.id === null || existing.id === brief.id) {
          updateSession(convId, (s) =>
            s.activeRun
              ? { ...s, activeRun: { ...s.activeRun, id: brief.id, status: brief.status } }
              : s,
          );
          if (activeIdRef.current === convId) {
            void attachDetailStreamRef.current(convId, brief.id);
          }
        }
        return;
      }

      updateSession(convId, (s) => {
        const last = s.messages[s.messages.length - 1];
        if (brief.action === "regenerate" && last?.role === "assistant") {
          const updatedMessages = s.messages.map((m, idx) =>
            idx === s.messages.length - 1
              ? {
                  ...m,
                  id: 0,
                  content: "",
                  status: "streaming" as const,
                  blocks: [],
                  run_id: brief.id,
                  errorMessage: undefined,
                  retryable: undefined,
                  elapsedMs: undefined,
                  progress: undefined,
                }
              : m,
          );
          return {
            ...s,
            messages: updatedMessages,
            activeRun: {
              id: brief.id,
              action: "regenerate",
              status: brief.status,
              assistantClientId: last.clientId,
              lastCursor: 0,
              doneReceived: false,
              cancelRequested: false,
              restoreOnError: last,
            },
          };
        }

        const clientId = nextClientId("resumed");
        const placeholder: ChatMessageItem = {
          id: 0,
          clientId,
          role: "assistant",
          content: "",
          status: "streaming",
          blocks: [],
          run_id: brief.id,
          created_at: brief.created_at,
        };
        return {
          ...s,
          messages: [...s.messages, placeholder],
          activeRun: {
            id: brief.id,
            action: brief.action,
            status: brief.status,
            assistantClientId: clientId,
            lastCursor: 0,
            doneReceived: false,
            cancelRequested: false,
          },
        };
      });

      if (activeIdRef.current === convId) {
        void attachDetailStreamRef.current(convId, brief.id);
      }
    },
    [updateSession],
  );

  const loadMessages = useCallback(
    async (conversationId: string) => {
      loadAbortRef.current?.abort();
      const ctrl = new AbortController();
      loadAbortRef.current = ctrl;
      updateSession(conversationId, (s) => ({ ...s, loadingMessages: true }));
      try {
        const rows = (await api.listMessages(conversationId, ctrl.signal)) ?? [];
        if (ctrl.signal.aborted) return;
        updateSession(conversationId, (s) => ({
          ...s,
          messages: toClientMessages(rows),
          loaded: true,
          loadingMessages: false,
          needsReload: false,
        }));
        const remoteRun = conversationsRef.current.find((c) => c.id === conversationId)?.active_run;
        if (
          activeIdRef.current === conversationId &&
          remoteRun &&
          !sessionsRef.current[conversationId]?.activeRun
        ) {
          prepareAndAttachRemoteRun(conversationId, remoteRun);
        }
      } catch (err) {
        if ((err as Error).name === "AbortError") return;
        toast.error(err instanceof Error ? err.message : "加载消息失败");
        updateSession(conversationId, (s) => ({ ...s, messages: [], loadingMessages: false }));
      } finally {
        if (loadAbortRef.current === ctrl) {
          loadAbortRef.current = null;
          updateSession(conversationId, (s) =>
            s.loadingMessages ? { ...s, loadingMessages: false } : s,
          );
        }
      }
    },
    [prepareAndAttachRemoteRun, updateSession],
  );

  const attachDetailStream = useCallback(
    async (convId: string, runId: string): Promise<void> => {
      const currentRun = sessionsRef.current[convId]?.activeRun;
      if (!currentRun || currentRun.id !== runId || currentRun.doneReceived) return;
      if (activeIdRef.current !== convId) return;
      if (detailAbortRef.current?.convId === convId && detailAbortRef.current?.runId === runId) {
        return;
      }

      abortDetailStream();
      const ctrl = new AbortController();
      detailAbortRef.current = { convId, runId, ctrl };

      const assistantClientId = currentRun.assistantClientId;
      let receivedDone: boolean = currentRun.doneReceived;
      let streamError = "生成流提前结束，结果尚未确认保存";

      const updateAssistant = (
        updater: (msg: ChatMessageItem) => ChatMessageItem,
        allowAfterAbort = false,
      ) => {
        if (ctrl.signal.aborted && !allowAfterAbort) return;
        updateSession(convId, (s) => ({
          ...s,
          messages: s.messages.map((m) => (m.clientId === assistantClientId ? updater(m) : m)),
        }));
      };

      const patchConversationContext = (data: ContextEventData) => {
        setConversations((prev) => {
          const next = prev.map((c) =>
            c.id === convId
              ? {
                  ...c,
                  context_tokens: data.context_tokens,
                  context_window: data.context_window || c.context_window,
                  context_breakdown: data.context_breakdown ?? c.context_breakdown,
                }
              : c,
          );
          conversationsRef.current = next;
          return next;
        });
      };

      type StreamChunk =
        | { kind: "thinking"; data: ThinkingEventData }
        | { kind: "message"; data: MessageEventData };
      let pendingChunks: StreamChunk[] = [];
      let rafId: number | null = null;

      const clearPendingChunks = () => {
        if (rafId !== null && typeof cancelAnimationFrame === "function") {
          cancelAnimationFrame(rafId);
        }
        rafId = null;
        pendingChunks = [];
      };

      const flushChunks = (allowAfterAbort = false) => {
        if (rafId !== null && typeof cancelAnimationFrame === "function") {
          cancelAnimationFrame(rafId);
        }
        rafId = null;
        if (pendingChunks.length === 0) return;
        const batch = pendingChunks;
        pendingChunks = [];
        updateAssistant((m) => {
          let blocks = m.blocks ?? [];
          let progress = m.progress;
          let hasText = false;
          for (const chunk of batch) {
            if (chunk.data.text) {
              progress = clearModelProgress(progress, chunk.data.call_id);
            }
            if (chunk.kind === "thinking") {
              blocks = appendThinking(blocks, chunk.data);
            } else {
              blocks = appendText(blocks, chunk.data);
              hasText = true;
            }
          }
          return hasText
            ? { ...m, blocks, progress, content: extractCopyText(blocks) }
            : { ...m, blocks, progress };
        }, allowAfterAbort);
      };

      const scheduleChunk = (chunk: StreamChunk) => {
        if (chunk.data.reset) {
          flushChunks();
          updateAssistant((m) => {
            const blocks =
              chunk.kind === "thinking"
                ? appendThinking(m.blocks ?? [], chunk.data)
                : appendText(m.blocks ?? [], chunk.data);
            const progress = chunk.data.text
              ? clearModelProgress(m.progress, chunk.data.call_id)
              : m.progress;
            return chunk.kind === "message"
              ? { ...m, blocks, progress, content: extractCopyText(blocks) }
              : { ...m, blocks, progress };
          });
          return;
        }
        pendingChunks.push(chunk);
        if (typeof requestAnimationFrame !== "function") {
          flushChunks();
          return;
        }
        if (rafId === null) {
          rafId = requestAnimationFrame(() => flushChunks());
        }
      };

      try {
        await streamRun(
          runId,
          {
            onOpen(openedId) {
              const latest = sessionsRef.current[convId]?.activeRun;
              if (latest?.cancelRequested) {
                void api.cancelRun(openedId).catch((err: unknown) => {
                  toast.error(err instanceof Error ? err.message : "停止任务失败");
                });
              }
              updateAssistant((m) => ({ ...m, run_id: openedId, localOnly: false }));
            },
            onProgress(data) {
              flushChunks();
              updateAssistant((m) => ({
                ...m,
                progress: updateProgress(m.progress, data),
                blocks: updateTool(m.blocks ?? [], data),
              }));
            },
            onThinking(data) {
              scheduleChunk({ kind: "thinking", data });
            },
            onMessage(data) {
              scheduleChunk({ kind: "message", data });
            },
            onUsage(data) {
              updateAssistant((m) => ({ ...m, usage: data.cumulative_usage }));
            },
            onContext(data) {
              patchConversationContext(data);
            },
            onError(data) {
              flushChunks();
              streamError = data.message;
              updateAssistant((m) => ({
                ...m,
                blocks: closeOpenThinking(m.blocks ?? []),
                errorMessage: data.message,
                retryable: data.retryable,
                progress: undefined,
              }));
            },
            onEnd(data) {
              flushChunks();
              if (data.status === "cancelled" || data.message_id != null) receivedDone = true;
            },
            onDone(data) {
              flushChunks();
              receivedDone = true;
              const activeRun = sessionsRef.current[convId]?.activeRun;
              if (activeRun && activeRun.id === runId) activeRun.doneReceived = true;
              patchConversationContext(data);
              setConversationActiveRun(convId, null);
              updateAssistant((m) => {
                const blocks = finalizeBlocks(m.blocks ?? [], Date.now(), {
                  thinkingMs: data.thinking_ms,
                  status: data.status,
                });
                return {
                  ...m,
                  id: data.message_id || m.id,
                  status: data.status || "completed",
                  elapsedMs: data.elapsed_ms,
                  cachedTokens: data.cached_tokens,
                  modelCalls: data.model_calls,
                  usage: {
                    input_tokens: data.input_tokens ?? null,
                    output_tokens: data.output_tokens ?? null,
                    total_tokens: data.total_tokens ?? null,
                    complete: data.usage_complete,
                  },
                  localOnly: false,
                  progress: undefined,
                  blocks,
                  content: extractCopyText(blocks, m.content),
                };
              });
            },
          },
          ctrl.signal,
          {
            after: currentRun.lastCursor,
            saved: currentRun.doneReceived,
            onCursor(cursor) {
              const activeRun = sessionsRef.current[convId]?.activeRun;
              if (activeRun && activeRun.id === runId) activeRun.lastCursor = cursor;
            },
          },
        );

        if (ctrl.signal.aborted) return;
        if (!receivedDone) throw new Error(streamError);

        setConversationActiveRun(convId, null);
        updateSession(convId, (s) => ({
          ...s,
          activeRun: null,
          needsReload: activeIdRef.current !== convId,
        }));
        if (activeIdRef.current === convId) {
          await Promise.all([
            loadMessages(convId),
            loadConversations(),
            refreshOutputs(convId, true),
          ]);
        }
      } catch (err) {
        if (ctrl.signal.aborted) return;

        // 丢弃本轮失败前尚未刷入的待渲染分片，防止 finally 覆盖 restoreOnError 或已终结状态。
        clearPendingChunks();
        const errMsg = err instanceof Error ? err.message : "流式生成失败";
        const restore = sessionsRef.current[convId]?.activeRun?.restoreOnError;
        setConversationActiveRun(convId, null);
        updateSession(convId, (s) => ({
          ...s,
          activeRun: null,
          messages: s.messages.map((m) => {
            if (m.clientId !== assistantClientId) return m;
            if (restore) return restore;
            return {
              ...m,
              status: "failed",
              progress: undefined,
              blocks: finalizeBlocks(m.blocks ?? [], Date.now(), { status: "failed" }),
              errorMessage: errMsg,
              retryable: true,
            };
          }),
        }));
        toast.error(errMsg);
        if (activeIdRef.current === convId) void refreshOutputs(convId, true);
      } finally {
        // 切换会话中止订阅时，把已越过游标但未到 rAF 的分片刷回原会话，避免切回后丢失正文。
        flushChunks(ctrl.signal.aborted);
        if (!ctrl.signal.aborted) {
          updateAssistant((m) => ({ ...m, progress: undefined }));
        }
        if (detailAbortRef.current?.ctrl === ctrl) {
          detailAbortRef.current = null;
        }
      }
    },
    [abortDetailStream, loadConversations, loadMessages, refreshOutputs, setConversationActiveRun, updateSession],
  );

  attachDetailStreamRef.current = attachDetailStream;

  const activateConversation = useCallback(
    (id: string | null) => {
      loadAbortRef.current?.abort();
      outputsAbortRef.current?.abort();
      abortDetailStream();
      activeIdRef.current = id;
      setActiveId(id);
      if (!id) return;

      const s = sessionsRef.current[id];
      const remoteRun = conversationsRef.current.find((c) => c.id === id)?.active_run ?? null;

      if (s?.activeRun && s.activeRun.id && !s.activeRun.doneReceived) {
        void attachDetailStream(id, s.activeRun.id);
        if (!s.outputsLoaded || s.needsReload) void refreshOutputs(id, s.needsReload);
        return;
      }

      if (s?.activeRun && !s.activeRun.id) {
        if (!s.outputsLoaded) void refreshOutputs(id, false);
        return;
      }

      if (!s || !s.loaded || s.needsReload) {
        void loadMessages(id);
        void refreshOutputs(id, Boolean(s?.needsReload));
        return;
      }

      if (remoteRun) {
        prepareAndAttachRemoteRun(id, remoteRun);
      }
      if (!s.outputsLoaded) void refreshOutputs(id, false);
    },
    [abortDetailStream, attachDetailStream, loadMessages, prepareAndAttachRemoteRun, refreshOutputs],
  );

  // 初始化会话列表，并开启单条全局状态 SSE（所有后台会话实时同步）
  useEffect(() => {
    let active = true;
    void loadConversations(true).then((list) => {
      if (!active || !list) return;
      if (!activeIdRef.current && list[0]) {
        activateConversation(list[0].id);
      }
    });

    const statusCtrl = new AbortController();

    const handleSnapshot = (data: UserRunSnapshotEvent) => {
      const byConv = new Map(data.runs.map((r) => [r.conversation_id, r]));
      setConversations((prev) => {
        const next = prev.map((c) => {
          const snap = byConv.get(c.id);
          if (snap && isActiveStatus(snap.status)) {
            return {
              ...c,
              active_run: {
                id: snap.run_id,
                status: snap.status,
                action: snap.action,
                created_at: snap.created_at,
              },
            };
          }
          const localPending = sessionsRef.current[c.id]?.activeRun?.id === null;
          return localPending ? c : { ...c, active_run: null };
        });
        conversationsRef.current = next;
        return next;
      });

      for (const [convId, s] of Object.entries(sessionsRef.current)) {
        if (convId === DRAFT_KEY || !s.activeRun || s.activeRun.id === null) continue;
        if (byConv.has(convId)) continue;
        if (
          detailAbortRef.current?.convId === convId &&
          detailAbortRef.current?.runId === s.activeRun.id
        ) {
          continue;
        }
        updateSession(convId, (prev) => ({
          ...prev,
          activeRun: null,
          needsReload: true,
        }));
        if (activeIdRef.current === convId) {
          void loadMessages(convId);
          void refreshOutputs(convId, true);
        }
      }

      const currentId = activeIdRef.current;
      if (currentId) {
        const snap = byConv.get(currentId);
        const s = sessionsRef.current[currentId];
        if (snap && isActiveStatus(snap.status) && s?.loaded && !s.loadingMessages) {
          prepareAndAttachRemoteRun(currentId, {
            id: snap.run_id,
            status: snap.status,
            action: snap.action,
            created_at: snap.created_at,
          });
        }
      }
    };

    const handleStatus = (event: UserRunStatusEvent) => {
      const convId = event.conversation_id;
      if (isActiveStatus(event.status)) {
        const brief: ActiveRunBrief = {
          id: event.run_id,
          status: event.status,
          action: event.action,
          created_at: event.created_at,
        };
        setConversationActiveRun(convId, brief, event.title);

        const existing = sessionsRef.current[convId]?.activeRun;
        if (existing) {
          if (existing.id === null || existing.id === event.run_id) {
            updateSession(convId, (s) =>
              s.activeRun
                ? { ...s, activeRun: { ...s.activeRun, id: event.run_id, status: brief.status } }
                : s,
            );
            if (activeIdRef.current === convId) {
              void attachDetailStream(convId, event.run_id);
            }
          }
          return;
        }

        const session = sessionsRef.current[convId];
        if (activeIdRef.current === convId && session?.loaded && !session.loadingMessages) {
          prepareAndAttachRemoteRun(convId, brief);
        }
        return;
      }

      // 终态：若当前正好挂着同一 run 的详情流，交给详情流自身完成收尾；否则清理后台会话态
      setConversationActiveRun(convId, null);
      if (
        detailAbortRef.current?.convId === convId &&
        detailAbortRef.current?.runId === event.run_id
      ) {
        return;
      }

      const session = sessionsRef.current[convId];
      if (session?.activeRun && (session.activeRun.id === null || session.activeRun.id === event.run_id)) {
        updateSession(convId, (s) => ({
          ...s,
          activeRun: null,
          needsReload: true,
        }));
      } else if (session?.loaded) {
        updateSession(convId, (s) => ({ ...s, needsReload: true }));
      }

      if (activeIdRef.current === convId) {
        void Promise.all([
          loadMessages(convId),
          loadConversations(),
          refreshOutputs(convId, true),
        ]);
      } else {
        if (event.status === "failed") {
          const title = conversationsRef.current.find((c) => c.id === convId)?.title || "会话";
          toast.error(`「${title}」生成失败：${event.error || "未知错误"}`);
        }
        void loadConversations();
      }
    };

    void streamUserRunEvents(
      { onSnapshot: handleSnapshot, onStatus: handleStatus },
      statusCtrl.signal,
    ).catch((err: unknown) => {
      if (!statusCtrl.signal.aborted) {
        console.error("用户状态流异常终止", err);
      }
    });

    return () => {
      active = false;
      statusCtrl.abort();
      loadAbortRef.current?.abort();
      outputsAbortRef.current?.abort();
      abortDetailStream();
    };
  }, [
    abortDetailStream,
    activateConversation,
    attachDetailStream,
    loadConversations,
    loadMessages,
    prepareAndAttachRemoteRun,
    refreshOutputs,
    setConversationActiveRun,
    updateSession,
  ]);

  const selectConversation = useCallback(
    (id: string) => {
      if (id === activeIdRef.current) return;
      activateConversation(id);
    },
    [activateConversation],
  );

  const createConversation = useCallback(
    async (preserveDraft = false): Promise<Conversation | null> => {
      try {
        const conv = await api.createConversation();
        setConversations((prev) => {
          const next = [conv, ...prev.filter((c) => c.id !== conv.id)];
          conversationsRef.current = next;
          return next;
        });
        const draftBucket = sessionsRef.current[DRAFT_KEY];
        const shouldAdoptDraft = Boolean(preserveDraft && draftBucket);
        const hasPendingDraft = Boolean(draftBucket && hasDraftContent(draftBucket.draftBlocks));
        updateSession(conv.id, () => ({
          ...createEmptySession(),
          loaded: true,
          outputsLoaded: true,
          draftBlocks: shouldAdoptDraft
            ? draftBucket!.draftBlocks
            : preserveDraft
              ? INITIAL_EMPTY_DRAFT_BLOCKS
              : createEmptyDraftBlocks(),
        }));
        if (shouldAdoptDraft || hasPendingDraft) {
          updateSession(DRAFT_KEY, (s) => ({ ...s, draftBlocks: createEmptyDraftBlocks() }));
        }
        activateConversation(conv.id);
        return conv;
      } catch (err) {
        toast.error(err instanceof Error ? err.message : "创建会话失败");
        return null;
      }
    },
    [activateConversation, updateSession],
  );

  const renameConversation = useCallback(async (id: string, title: string): Promise<boolean> => {
    const trimmed = title.trim();
    if (!trimmed) return false;
    try {
      await api.renameConversation(id, trimmed);
      setConversations((prev) => {
        const next = prev.map((c) => (c.id === id ? { ...c, title: trimmed } : c));
        conversationsRef.current = next;
        return next;
      });
      toast.success("已更新会话标题");
      return true;
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "重命名会话失败");
      return false;
    }
  }, []);

  const deleteConversation = useCallback(
    async (id: string) => {
      try {
        await api.deleteConversation(id);
        const nextList = conversationsRef.current.filter((c) => c.id !== id);
        conversationsRef.current = nextList;
        setConversations(nextList);

        if (sessionsRef.current[id]) {
          const copy = { ...sessionsRef.current };
          delete copy[id];
          sessionsRef.current = copy;
          setSessions(copy);
        }

        if (activeIdRef.current === id) {
          activateConversation(nextList[0]?.id ?? null);
        }
        toast.success("已删除会话");
      } catch (err) {
        if (err instanceof ApiError && err.status === 409) {
          toast.error("该会话正在生成回答，请先停止生成后再删除");
          return;
        }
        toast.error(err instanceof Error ? err.message : "删除会话失败");
      }
    },
    [activateConversation],
  );

  const stopGeneration = useCallback(() => {
    const convId = activeIdRef.current;
    if (!convId) return;
    const activeRun = sessionsRef.current[convId]?.activeRun;
    if (!activeRun) return;
    activeRun.cancelRequested = true;
    if (activeRun.id) {
      void api.cancelRun(activeRun.id).catch((err: unknown) => {
        toast.error(err instanceof Error ? err.message : "停止任务失败");
      });
    }
  }, []);

  const sendMessage = useCallback(
    async (blocksToSend: ComposerDraftBlock[]): Promise<boolean> => {
      const input = buildInputContentBlocks(blocksToSend);
      if (input.length === 0) return false;

      let convId = activeIdRef.current;
      if (!convId) {
        const created = await createConversation(true);
        if (!created) return false;
        convId = created.id;
      }

      if (sessionsRef.current[convId]?.activeRun) return false;

      const now = new Date().toISOString();
      const userClientId = nextClientId("user");
      const assistantClientId = nextClientId("assistant");
      const optimisticContent = buildOptimisticUserContent(blocksToSend);
      const optimisticAttachments = optimisticContent.flatMap((b) =>
        b.type === "text" ? [] : [b.attachment],
      );

      const optimisticUser: ChatMessageItem = {
        id: 0,
        clientId: userClientId,
        role: "user",
        content: extractUserCopyText(optimisticContent),
        contentBlocks: optimisticContent,
        status: "completed",
        attachments: optimisticAttachments.length > 0 ? optimisticAttachments : undefined,
        localOnly: true,
        created_at: now,
      };

      const optimisticAssistant: ChatMessageItem = {
        id: 0,
        clientId: assistantClientId,
        role: "assistant",
        content: "",
        status: "streaming",
        blocks: [],
        localOnly: true,
        created_at: now,
      };

      updateSession(convId, (s) => ({
        ...s,
        draftBlocks: createEmptyDraftBlocks(),
        messages: [...s.messages, optimisticUser, optimisticAssistant],
        activeRun: {
          id: null,
          action: "send",
          status: "queued",
          assistantClientId,
          userClientId,
          lastCursor: 0,
          doneReceived: false,
          cancelRequested: false,
        },
      }));
      setConversationActiveRun(convId, { id: "", status: "queued", action: "send", created_at: now });

      try {
        const run = await api.startRun(convId, {
          action: "send",
          content: input,
          enable_thinking: enableThinkingRef.current,
        });

        const existingRun = sessionsRef.current[convId]?.activeRun;
        const cancelRequested = Boolean(existingRun?.cancelRequested);
        updateSession(convId, (s) => ({
          ...s,
          messages: s.messages.map((m) =>
            m.clientId === userClientId || m.clientId === assistantClientId
              ? {
                  ...m,
                  localOnly: false,
                  run_id: m.clientId === assistantClientId ? run.id : m.run_id,
                }
              : m,
          ),
          activeRun: s.activeRun
            ? {
                ...s.activeRun,
                id: run.id,
                status: run.status === "running" ? "running" : "queued",
              }
            : null,
        }));
        if (existingRun) {
          setConversationActiveRun(convId, {
            id: run.id,
            status: run.status === "running" ? "running" : "queued",
            action: "send",
            created_at: run.created_at,
          });
        }

        if (cancelRequested) {
          void api.cancelRun(run.id).catch((err: unknown) => {
            toast.error(err instanceof Error ? err.message : "停止任务失败");
          });
        }
        if (existingRun && activeIdRef.current === convId) {
          void attachDetailStream(convId, run.id);
        }
        return true;
      } catch (err) {
        setConversationActiveRun(convId, null);
        updateSession(convId, (s) => ({
          ...s,
          activeRun: null,
          messages: s.messages.filter(
            (m) => m.clientId !== userClientId && m.clientId !== assistantClientId,
          ),
          draftBlocks: hasDraftContent(s.draftBlocks) ? s.draftBlocks : blocksToSend,
        }));
        toast.error(err instanceof Error ? err.message : "发送消息失败");
        return false;
      }
    },
    [attachDetailStream, createConversation, setConversationActiveRun, updateSession],
  );

  const retryMessage = useCallback(
    async (assistantClientId: string) => {
      const convId = activeIdRef.current;
      if (!convId) return;
      const session = sessionsRef.current[convId];
      if (!session || session.activeRun) return;

      const idx = session.messages.findIndex((m) => m.clientId === assistantClientId);
      if (idx < 0 || idx !== session.messages.length - 1) return;

      const targetMsg = session.messages[idx];
      const prevUser = session.messages.slice(0, idx).findLast((m) => m.role === "user");
      if (!prevUser) return;

      if (targetMsg.localOnly && targetMsg.id === 0) {
        const removeIds = new Set<string>([targetMsg.clientId]);
        if (prevUser.localOnly && prevUser.id === 0) removeIds.add(prevUser.clientId);
        updateSession(convId, (s) => ({
          ...s,
          messages: s.messages.filter((m) => !removeIds.has(m.clientId)),
        }));
        await sendMessage(draftBlocksFromUserContent(prevUser.contentBlocks, prevUser.content));
        return;
      }

      const now = new Date().toISOString();
      updateSession(convId, (s) => ({
        ...s,
        messages: s.messages.map((m) =>
          m.clientId === assistantClientId
            ? {
                ...m,
                id: 0,
                content: "",
                status: "streaming",
                blocks: [],
                errorMessage: undefined,
                retryable: undefined,
                elapsedMs: undefined,
                progress: undefined,
                localOnly: false,
              }
            : m,
        ),
        activeRun: {
          id: null,
          action: "regenerate",
          status: "queued",
          assistantClientId,
          lastCursor: 0,
          doneReceived: false,
          cancelRequested: false,
          restoreOnError: targetMsg,
        },
      }));
      setConversationActiveRun(convId, {
        id: "",
        status: "queued",
        action: "regenerate",
        created_at: now,
      });

      try {
        const run = await api.startRun(convId, {
          action: "regenerate",
          enable_thinking: enableThinkingRef.current,
        });
        const existingRun = sessionsRef.current[convId]?.activeRun;
        const cancelRequested = Boolean(existingRun?.cancelRequested);
        updateSession(convId, (s) => ({
          ...s,
          messages: s.messages.map((m) =>
            m.clientId === assistantClientId ? { ...m, run_id: run.id } : m,
          ),
          activeRun: s.activeRun
            ? {
                ...s.activeRun,
                id: run.id,
                status: run.status === "running" ? "running" : "queued",
              }
            : null,
        }));
        if (existingRun) {
          setConversationActiveRun(convId, {
            id: run.id,
            status: run.status === "running" ? "running" : "queued",
            action: "regenerate",
            created_at: run.created_at,
          });
        }

        if (cancelRequested) {
          void api.cancelRun(run.id).catch((err: unknown) => {
            toast.error(err instanceof Error ? err.message : "停止任务失败");
          });
        }
        if (existingRun && activeIdRef.current === convId) {
          void attachDetailStream(convId, run.id);
        }
      } catch (err) {
        setConversationActiveRun(convId, null);
        updateSession(convId, (s) => ({
          ...s,
          activeRun: null,
          messages: s.messages.map((m) => (m.clientId === assistantClientId ? targetMsg : m)),
        }));
        toast.error(err instanceof Error ? err.message : "重新生成失败");
      }
    },
    [attachDetailStream, sendMessage, setConversationActiveRun, updateSession],
  );

  const clearOutputNewFlag = useCallback(
    (path: string): void => {
      const convId = activeIdRef.current;
      if (!convId) return;
      updateSession(convId, (s) => {
        if (!s.newOutputPaths.has(path)) return s;
        const next = new Set(s.newOutputPaths);
        next.delete(path);
        return { ...s, newOutputPaths: next };
      });
    },
    [updateSession],
  );

  const setDraftBlocks = useCallback(
    (next: ComposerDraftBlock[] | ((prev: ComposerDraftBlock[]) => ComposerDraftBlock[])) => {
      const key = activeIdRef.current ?? DRAFT_KEY;
      updateSession(key, (s) => {
        const resolved = typeof next === "function" ? next(s.draftBlocks) : next;
        return resolved === s.draftBlocks ? s : { ...s, draftBlocks: resolved };
      });
    },
    [updateSession],
  );

  const setDraftText = useCallback(
    (text: string) => {
      const key = activeIdRef.current ?? DRAFT_KEY;
      updateSession(key, (s) => {
        if (!s.draftBlocks.some((b) => b.type !== "text")) {
          return { ...s, draftBlocks: createDraftFromText(text) };
        }
        // 已上传附件时点击引导问题，保留附件并将引导文本填入末尾文本块。
        const next = [...s.draftBlocks];
        const lastIdx = next.length - 1;
        if (lastIdx >= 0 && next[lastIdx].type === "text") {
          next[lastIdx] = { ...next[lastIdx], text };
        } else {
          next.push(...createDraftFromText(text));
        }
        return { ...s, draftBlocks: next };
      });
    },
    [updateSession],
  );

  const insertAttachment = useCallback(
    (
      conversationId: string,
      attachment: Attachment,
      target?: DraftCursorTarget | null,
    ): string => {
      let focusBlockId = "";
      updateSession(conversationId, (s) => {
        const inserted = insertAttachmentIntoDraft(s.draftBlocks, attachment, target);
        focusBlockId = inserted.focusBlockId;
        return { ...s, draftBlocks: inserted.blocks };
      });
      return focusBlockId;
    },
    [updateSession],
  );

  const activeSession = activeId ? (sessions[activeId] ?? EMPTY_SESSION) : EMPTY_SESSION;
  const draftSession = getDraftSession(sessions, activeId);
  const activeConversation = conversations.find((c) => c.id === activeId) ?? null;

  return {
    conversations,
    loadingConversations,
    activeId,
    activeConversation,
    messages: activeSession.messages,
    loadingMessages: activeSession.loadingMessages,
    streaming: Boolean(activeSession.activeRun),
    outputs: activeSession.outputs,
    loadingOutputs: activeSession.loadingOutputs,
    outputError: activeSession.outputError,
    refreshOutputs,
    newOutputPaths: activeSession.newOutputPaths,
    clearOutputNewFlag,
    draftBlocks: draftSession.draftBlocks,
    setDraftBlocks,
    setDraftText,
    insertAttachment,
    enableThinking,
    setEnableThinking,
    selectConversation,
    createConversation,
    renameConversation,
    deleteConversation,
    sendMessage,
    retryMessage,
    stopGeneration,
  };
}
