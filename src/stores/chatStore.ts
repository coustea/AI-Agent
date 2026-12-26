// chatStore.ts 基于 Zustand 统一管理会话列表、草稿/消息分片、SSE 详情流与全局运行状态协调。
import { toast } from "sonner";
import { create } from "zustand";
import { createJSONStorage, persist } from "zustand/middleware";

import { safeLocalStorage } from "@/stores/workspaceStore";

import { api, ApiError } from "@/lib/api";
import {
  applySessionUpdate,
  createEmptySession,
  DRAFT_KEY,
  INITIAL_EMPTY_DRAFT_BLOCKS,
  isActiveStatus,
  nextClientId,
  resetAssistantMessageForRun,
  toClientMessages,
  type ActiveRunState,
  type ConversationSession,
} from "@/lib/chatSession";
import {
  buildInputContentBlocks,
  buildOptimisticUserContent,
  createDraftFromText,
  createEmptyDraftBlocks,
  draftBlocksFromUserContent,
  hasDraftContent,
  insertAttachmentIntoDraft,
  type DraftCursorTarget,
} from "@/lib/draftBlocks";
import { formatRunToastError, formatUserError } from "@/lib/errors";
import {
  appendText,
  appendThinking,
  clearTutorModelProgress,
  extractCopyText,
  finalizeBlocks,
  isIncompleteStatus,
  updateProgress,
  updateTimelineProgress,
} from "@/lib/messageTimeline";
import { streamRun, streamUserRunEvents } from "@/lib/sse";
import { buildReasoning, DEFAULT_REASONING_EFFORT, isReasoningEffort } from "@/lib/thinking";
import type {
  ActiveRunBrief,
  AgentRun,
  Attachment,
  ChatMessageItem,
  ComposerDraftBlock,
  Conversation,
  MessageEventData,
  ReasoningEffort,
  RunAction,
  ThinkingEventData,
  UserRunSnapshotEvent,
  UserRunStatusEvent,
} from "@/types/api";

type StreamChunk =
  | { kind: "thinking"; data: ThinkingEventData }
  | { kind: "message"; data: MessageEventData };

// 流式文本按短窗口合并提交，避免每个 token 都触发完整 Markdown 解析和布局。
const STREAM_FLUSH_INTERVAL_MS = 50;

// 运行期句柄保持在模块级，不进入 React 渲染状态。
let loadAbort: AbortController | null = null;
let outputsAbort: AbortController | null = null;
let contextAbort: AbortController | null = null;
let detailAbort: { convId: string; runId: string; ctrl: AbortController } | null = null;
let creatingConvPromise: Promise<string | null> | null = null;

function abortDetailStream(): void {
  detailAbort?.ctrl.abort();
  detailAbort = null;
}

function isWatchingRun(convId: string, runId: string): boolean {
  return detailAbort?.convId === convId && detailAbort?.runId === runId;
}

function makePendingRunBrief(action: RunAction, createdAt: string): ActiveRunBrief {
  return { id: "", turn_id: 0, status: "queued", action, created_at: createdAt };
}

function cancelRunWithToast(runId: string): void {
  void api.cancelRun(runId).catch((err: unknown) => {
    toast.error(formatUserError(err, "停止任务失败"));
  });
}

interface ChatStoreState {
  conversations: Conversation[];
  loadingConversations: boolean;
  activeId: string | null;
  sessions: Record<string, ConversationSession>;
  enableThinking: boolean;
  reasoningEffort: ReasoningEffort;

  init: () => () => void;
  reset: () => void;
  setEnableThinking: (enabled: boolean) => void;
  setReasoningEffort: (effort: ReasoningEffort) => void;
  selectConversation: (id: string) => void;
  createConversation: (preserveDraft?: boolean) => Promise<Conversation | null>;
  ensureConversationId: () => Promise<string | null>;
  renameConversation: (id: string, title: string) => Promise<boolean>;
  deleteConversation: (id: string) => Promise<void>;
  refreshOutputs: (conversationId?: string | null, markNew?: boolean) => Promise<void>;
  refreshContextUsage: (conversationId?: string | null) => Promise<void>;
  clearOutputNewFlag: (name: string) => void;
  sendMessage: (blocksToSend: ComposerDraftBlock[]) => Promise<boolean>;
  retryMessage: (assistantClientId: string, mode?: "resume" | "regenerate") => Promise<void>;
  stopGeneration: () => void;
  setDraftBlocks: (
    next: ComposerDraftBlock[] | ((prev: ComposerDraftBlock[]) => ComposerDraftBlock[]),
  ) => void;
  setDraftText: (text: string) => void;
  setDraftTurnId: (conversationId: string, turnId: number | null) => void;
  insertAttachment: (
    conversationId: string,
    attachment: Attachment,
    target?: DraftCursorTarget | null,
  ) => string;
}

export const useChatStore = create<ChatStoreState>()(
  persist(
    (set, get) => {
      const updateSession = (
        key: string,
        updater: (prev: ConversationSession) => ConversationSession,
      ) => {
        set((state) => {
          const next = applySessionUpdate(state.sessions, key, updater);
          return next === state.sessions ? state : { sessions: next };
        });
      };

      const setConversationActiveRun = (convId: string, activeRun: ActiveRunBrief | null) => {
        set((state) => {
          let changed = false;
          const next = state.conversations.map((c) => {
            if (c.id !== convId) return c;
            if (
              c.active_run?.id === activeRun?.id &&
              c.active_run?.turn_id === activeRun?.turn_id &&
              c.active_run?.status === activeRun?.status &&
              c.active_run?.action === activeRun?.action
            ) {
              return c;
            }
            changed = true;
            return { ...c, active_run: activeRun };
          });
          return changed ? { conversations: next } : state;
        });
      };

      const patchActiveRun = (
        convId: string,
        runId: string | null,
        patch: Partial<ActiveRunState>,
      ) => {
        updateSession(convId, (s) => {
          if (!s.activeRun) return s;
          if (runId !== null && s.activeRun.id !== runId) return s;
          return { ...s, activeRun: { ...s.activeRun, ...patch } };
        });
      };

      const loadConversations = async (showErrorToast = false): Promise<Conversation[] | null> => {
        try {
          const list = (await api.listConversations(50)) ?? [];
          set({ conversations: list });
          return list;
        } catch (err) {
          if (showErrorToast) {
            toast.error(formatUserError(err, "加载会话列表失败"));
          }
          return null;
        } finally {
          set({ loadingConversations: false });
        }
      };

      const refreshContextUsage = async (conversationId?: string | null): Promise<void> => {
        const targetId = conversationId ?? get().activeId;
        if (!targetId) return;
        contextAbort?.abort();
        const ctrl = new AbortController();
        contextAbort = ctrl;
        try {
          const snapshot = await api.getConversationContext(targetId, ctrl.signal);
          if (ctrl.signal.aborted) return;
          updateSession(targetId, (s) => ({ ...s, contextUsage: snapshot }));
        } catch (err) {
          if ((err as Error).name === "AbortError") return;
        } finally {
          if (contextAbort === ctrl) contextAbort = null;
        }
      };

      const loadMessages = async (conversationId: string): Promise<void> => {
        loadAbort?.abort();
        const ctrl = new AbortController();
        loadAbort = ctrl;
        // 已加载会话只在后台刷新事实行：保留现有消息与挂载中的 HTML iframe，仅首次加载才展示骨架屏。
        updateSession(conversationId, (s) => ({
          ...s,
          loadingMessages: !s.loaded,
        }));
        try {
          const rows = (await api.listMessages(conversationId, ctrl.signal)) ?? [];
          if (ctrl.signal.aborted) return;
          updateSession(conversationId, (s) => ({
            ...s,
            messages: toClientMessages(rows, s.messages),
            loaded: true,
            loadingMessages: false,
            needsReload: false,
            contextUsage: rows.length === 0 ? null : s.contextUsage,
          }));
          if (rows.length > 0 && get().activeId === conversationId) {
            void refreshContextUsage(conversationId);
          }
        } catch (err) {
          if ((err as Error).name === "AbortError") return;
          toast.error(formatUserError(err, "加载消息失败"));
          // 刷新失败不能清空已展示的历史图解；保留最后一次成功加载的消息内容。
          updateSession(conversationId, (s) => ({ ...s, loadingMessages: false }));
        } finally {
          if (loadAbort === ctrl) {
            loadAbort = null;
            updateSession(conversationId, (s) =>
              s.loadingMessages ? { ...s, loadingMessages: false } : s,
            );
          }
        }
      };

      const onRunCompleted = async (convId: string): Promise<void> => {
        await Promise.all([
          loadMessages(convId),
          loadConversations(false),
          get().refreshOutputs(convId, true),
        ]);
      };

      const attachDetailStream = async (convId: string, runId: string): Promise<void> => {
        const currentRun = get().sessions[convId]?.activeRun;
        if (!currentRun || currentRun.id !== runId || currentRun.ended) return;
        if (get().activeId !== convId || isWatchingRun(convId, runId)) return;

        abortDetailStream();
        const ctrl = new AbortController();
        detailAbort = { convId, runId, ctrl };

        const assistantClientId = currentRun.assistantClientId;
        let receivedEnd = false;

        const updateAssistant = (updater: (msg: ChatMessageItem) => ChatMessageItem) => {
          if (ctrl.signal.aborted) return;
          updateSession(convId, (s) => ({
            ...s,
            messages: s.messages.map((m) => (m.clientId === assistantClientId ? updater(m) : m)),
          }));
        };

        // 重放前清空本运行助手消息：通道保留活跃运行的全部事件，从 0 重放可还原一致时间线。
        updateAssistant((m) => ({
          ...m,
          status: "streaming",
          blocks: [],
          progress: undefined,
          content: "",
          errorMessage: undefined,
          errorCode: undefined,
        }));

        let pendingChunks: StreamChunk[] = [];
        let flushTimer: ReturnType<typeof setTimeout> | null = null;

        /** 取消待提交定时器，防止切换会话或终止后延迟写入旧消息。 */
        const clearFlushTimer = () => {
          if (flushTimer !== null) {
            clearTimeout(flushTimer);
            flushTimer = null;
          }
        };

        /** 一次提交缓冲内全部分片，减少 Markdown 重解析与工作台重渲染次数。 */
        const flushChunks = () => {
          clearFlushTimer();
          if (pendingChunks.length === 0) return;
          const batch = pendingChunks;
          pendingChunks = [];
          updateAssistant((m) => {
            let blocks = m.blocks ?? [];
            let progress = m.progress;
            for (const chunk of batch) {
              if (chunk.data.text) progress = clearTutorModelProgress(progress);
              blocks =
                chunk.kind === "thinking"
                  ? appendThinking(blocks, chunk.data)
                  : appendText(blocks, chunk.data);
            }
            return { ...m, blocks, progress };
          });
        };

        /** 先合并相邻同流分片，再按约 50ms 窗口提交一次；空定时器保证每个批次只调度一次。 */
        const scheduleChunk = (chunk: StreamChunk) => {
          if (chunk.kind === "thinking") {
            const last = pendingChunks[pendingChunks.length - 1];
            if (last?.kind === "thinking" && last.data.call_id === chunk.data.call_id) {
              pendingChunks[pendingChunks.length - 1] = {
                kind: "thinking",
                data: {
                  ...last.data,
                  text: `${last.data.text ?? ""}${chunk.data.text ?? ""}`,
                },
              };
              return;
            }
          } else {
            const last = pendingChunks[pendingChunks.length - 1];
            if (last?.kind === "message" && last.data.call_id === chunk.data.call_id) {
              pendingChunks[pendingChunks.length - 1] = {
                kind: "message",
                data: {
                  ...last.data,
                  text: `${last.data.text ?? ""}${chunk.data.text ?? ""}`,
                },
              };
              return;
            }
          }
          pendingChunks.push(chunk);
          if (flushTimer === null) {
            flushTimer = setTimeout(() => {
              flushTimer = null;
              flushChunks();
            }, STREAM_FLUSH_INTERVAL_MS);
          }
        };

        try {
          await streamRun(
            runId,
            {
              onOpen(openedId) {
                if (get().sessions[convId]?.activeRun?.cancelRequested) {
                  cancelRunWithToast(openedId);
                }
                updateAssistant((m) => ({ ...m, run_id: openedId, localOnly: false }));
              },
              onProgress(data) {
                flushChunks();
                updateAssistant((m) => ({
                  ...m,
                  progress:
                    data.phase === "model" ? updateProgress(m.progress, data) : m.progress,
                  blocks: updateTimelineProgress(m.blocks ?? [], data),
                }));
              },
              onContext(data) {
                if (ctrl.signal.aborted) return;
                updateSession(convId, (s) => ({
                  ...s,
                  contextUsage: {
                    ...data,
                    clear_tools_ratio: data.clear_tools_ratio ?? s.contextUsage?.clear_tools_ratio,
                    summarize_ratio: data.summarize_ratio ?? s.contextUsage?.summarize_ratio,
                  },
                }));
              },
              onThinking(data) {
                scheduleChunk({ kind: "thinking", data });
              },
              onMessage(data) {
                scheduleChunk({ kind: "message", data });
              },
              onEnd(data) {
                flushChunks();
                receivedEnd = true;
                const status = data.status ?? "failed";
                const errorMessage =
                  status === "completed" || status === "cancelled"
                    ? undefined
                    : data.error || "回答生成中断";
                const errorCode =
                  status === "completed" || status === "cancelled"
                    ? undefined
                    : data.error_code;
                patchActiveRun(convId, runId, { ended: true });
                updateAssistant((m) => {
                  const blocks = finalizeBlocks(m.blocks ?? [], Date.now(), { status });
                  return {
                    ...m,
                    status,
                    localOnly: false,
                    progress: undefined,
                    blocks,
                    content: extractCopyText(blocks, m.content),
                    errorMessage,
                    errorCode,
                  };
                });
              },
            },
            ctrl.signal,
          );

          if (ctrl.signal.aborted) return;
          if (!receivedEnd) throw new Error("事件流提前结束，结果尚未确认保存");

          setConversationActiveRun(convId, null);
          updateSession(convId, (s) => ({
            ...s,
            activeRun: null,
            needsReload: get().activeId !== convId,
          }));
          if (get().activeId === convId) {
            await onRunCompleted(convId);
          }
        } catch (err) {
          if (ctrl.signal.aborted) return;
          clearFlushTimer();
          pendingChunks = [];
          const errMsg = formatUserError(err, "连接中断，未能确认回答保存状态");
          const restore = get().sessions[convId]?.activeRun?.restoreOnError;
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
                errorCode: "upstream_unavailable",
              };
            }),
          }));
          if (restore) {
            toast.error(errMsg);
          }
          if (get().activeId === convId) {
            void get().refreshOutputs(convId, true);
          }
        } finally {
          clearFlushTimer();
          pendingChunks = [];
          if (!ctrl.signal.aborted) {
            updateAssistant((m) => ({ ...m, progress: undefined }));
          }
          if (detailAbort?.ctrl === ctrl) {
            detailAbort = null;
          }
        }
      };

      const prepareAndAttachRemoteRun = (convId: string, brief: ActiveRunBrief) => {
        const existing = get().sessions[convId]?.activeRun;
        if (existing) {
          if (existing.id === null || existing.id === brief.id) {
            patchActiveRun(convId, existing.id, { id: brief.id });
            if (get().activeId === convId) void attachDetailStream(convId, brief.id);
          }
          return;
        }

        updateSession(convId, (s) => {
          const last = [...s.messages].reverse().find(
            (m) => m.role === "assistant" && m.turn_id === brief.turn_id,
          ) ?? s.messages[s.messages.length - 1];
          if (
            (brief.action === "regenerate" || brief.action === "resume")
            && last?.role === "assistant"
          ) {
            return {
              ...s,
              messages: s.messages.map((m) =>
                m.clientId === last.clientId
                  ? resetAssistantMessageForRun(m, brief.id)
                  : m,
              ),
              activeRun: {
                id: brief.id,
                assistantClientId: last.clientId,
                ended: false,
                cancelRequested: false,
                restoreOnError: last,
              },
            };
          }

          const clientId = nextClientId("resumed");
          const placeholder: ChatMessageItem = {
            id: 0,
            turn_id: brief.turn_id,
            clientId,
            role: "assistant",
            content: "",
            status: "streaming",
            blocks: [],
            run_id: brief.id,
            created_at: brief.created_at,
          };
          let insertAt = s.messages.length;
          const matchIndexes = s.messages
            .map((m, index) => (m.turn_id === brief.turn_id ? index : -1))
            .filter((index) => index >= 0);
          if (matchIndexes.length > 0) insertAt = matchIndexes[matchIndexes.length - 1] + 1;
          const nextMessages = [...s.messages];
          nextMessages.splice(insertAt, 0, placeholder);
          return {
            ...s,
            messages: nextMessages,
            activeRun: {
              id: brief.id,
              assistantClientId: clientId,
              ended: false,
              cancelRequested: false,
            },
          };
        });

        if (get().activeId === convId) {
          void attachDetailStream(convId, brief.id);
        }
      };

      const finalizeStartedRun = (
        convId: string,
        run: AgentRun,
        action: RunAction,
        assistantClientId: string,
        userClientId?: string,
      ) => {
        const existingRun = get().sessions[convId]?.activeRun;
        const cancelRequested = Boolean(existingRun?.cancelRequested);
        const nextStatus = run.status === "running" ? "running" : "queued";

        updateSession(convId, (s) => ({
          ...s,
          messages: s.messages.map((m) => {
            if (m.clientId === assistantClientId) {
              return { ...m, localOnly: false, run_id: run.id, turn_id: run.turn_id };
            }
            if (userClientId && m.clientId === userClientId) {
              return { ...m, localOnly: false, turn_id: run.turn_id };
            }
            return m;
          }),
          draftTurnId: null,
          activeRun: s.activeRun ? { ...s.activeRun, id: run.id } : null,
        }));

        if (existingRun) {
          setConversationActiveRun(convId, {
            id: run.id,
            turn_id: run.turn_id,
            status: nextStatus,
            action,
            created_at: run.created_at,
          });
        }
        if (cancelRequested) cancelRunWithToast(run.id);
        if (existingRun && get().activeId === convId) {
          void attachDetailStream(convId, run.id);
        }
      };

      const loadAndAttachIfNeeded = async (conversationId: string) => {
        await loadMessages(conversationId);
        const remoteRun = get().conversations.find((c) => c.id === conversationId)?.active_run;
        if (
          get().activeId === conversationId &&
          remoteRun?.id &&
          !get().sessions[conversationId]?.activeRun
        ) {
          prepareAndAttachRemoteRun(conversationId, remoteRun);
        }
      };

      const activateConversation = (id: string | null) => {
        loadAbort?.abort();
        outputsAbort?.abort();
        abortDetailStream();
        set({ activeId: id });
        if (!id) return;

        const s = get().sessions[id];
        const remoteRun = get().conversations.find((c) => c.id === id)?.active_run ?? null;

        if (s?.activeRun?.id && !s.activeRun.ended) {
          void attachDetailStream(id, s.activeRun.id);
          if (!s.outputsLoaded || s.needsReload) void get().refreshOutputs(id, s.needsReload);
          return;
        }
        if (s?.activeRun && !s.activeRun.id) {
          if (!s.outputsLoaded) void get().refreshOutputs(id, false);
          return;
        }
        if (!s || !s.loaded || s.needsReload) {
          void loadAndAttachIfNeeded(id);
          void get().refreshOutputs(id, Boolean(s?.needsReload));
          return;
        }
        if (remoteRun?.id) prepareAndAttachRemoteRun(id, remoteRun);
        if (!s.outputsLoaded) void get().refreshOutputs(id, false);
      };

      const handleUserRunSnapshot = (data: UserRunSnapshotEvent) => {
        const byConv = new Map(data.runs.map((r) => [r.conversation_id, r]));
        set((state) => ({
          conversations: state.conversations.map((c) => {
            const snap = byConv.get(c.id);
            if (snap && isActiveStatus(snap.status)) {
              return {
                ...c,
                active_run: {
                  id: snap.run_id,
                  turn_id: snap.turn_id,
                  status: snap.status,
                  action: snap.action,
                  created_at: snap.created_at,
                },
              };
            }
            const localPending = state.sessions[c.id]?.activeRun?.id === null;
            return localPending ? c : { ...c, active_run: null };
          }),
        }));

        for (const [convId, s] of Object.entries(get().sessions)) {
          if (convId === DRAFT_KEY || !s.activeRun || s.activeRun.id === null) continue;
          if (byConv.has(convId) || isWatchingRun(convId, s.activeRun.id)) continue;
          updateSession(convId, (prev) => ({ ...prev, activeRun: null, needsReload: true }));
          if (get().activeId === convId) {
            void loadMessages(convId);
            void get().refreshOutputs(convId, true);
          }
        }

        const currentId = get().activeId;
        if (currentId) {
          const snap = byConv.get(currentId);
          const s = get().sessions[currentId];
          if (snap && isActiveStatus(snap.status) && s?.loaded && !s.loadingMessages) {
            prepareAndAttachRemoteRun(currentId, {
              id: snap.run_id,
              turn_id: snap.turn_id,
              status: snap.status,
              action: snap.action,
              created_at: snap.created_at,
            });
          }
        }
      };

      const handleUserRunStatus = (event: UserRunStatusEvent) => {
        const convId = event.conversation_id;
        if (isActiveStatus(event.status)) {
          const brief: ActiveRunBrief = {
            id: event.run_id,
            turn_id: event.turn_id,
            status: event.status,
            action: event.action,
            created_at: event.created_at,
          };
          setConversationActiveRun(convId, brief);
          const session = get().sessions[convId];
          if (
            session?.activeRun ||
            (get().activeId === convId && session?.loaded && !session.loadingMessages)
          ) {
            prepareAndAttachRemoteRun(convId, brief);
          }
          return;
        }

        setConversationActiveRun(convId, null);
        if (isWatchingRun(convId, event.run_id)) return;

        const session = get().sessions[convId];
        if (
          session?.activeRun &&
          (session.activeRun.id === null || session.activeRun.id === event.run_id)
        ) {
          updateSession(convId, (s) => ({ ...s, activeRun: null, needsReload: true }));
        } else if (session?.loaded) {
          updateSession(convId, (s) => ({ ...s, needsReload: true }));
        }

        if (get().activeId === convId) {
          void onRunCompleted(convId);
        } else {
          if (event.status === "failed") {
            const title = get().conversations.find((c) => c.id === convId)?.title || "会话";
            toast.error(formatRunToastError(event.error_code, title));
          }
          void loadConversations(false);
        }
      };

      return {
        conversations: [],
        loadingConversations: true,
        activeId: null,
        sessions: {},
        enableThinking: false,
        reasoningEffort: DEFAULT_REASONING_EFFORT,

        init() {
          let active = true;
          void loadConversations(true).then((list) => {
            if (!active || !list) return;
            if (!get().activeId && list[0]) {
              activateConversation(list[0].id);
            }
          });

          const statusCtrl = new AbortController();
          void streamUserRunEvents(
            { onSnapshot: handleUserRunSnapshot, onStatus: handleUserRunStatus },
            statusCtrl.signal,
          ).catch((err: unknown) => {
            if (!statusCtrl.signal.aborted) {
              console.error("用户状态流异常终止", err);
            }
          });

          return () => {
            active = false;
            statusCtrl.abort();
            loadAbort?.abort();
            outputsAbort?.abort();
            abortDetailStream();
          };
        },

        reset() {
          loadAbort?.abort();
          outputsAbort?.abort();
          abortDetailStream();
          creatingConvPromise = null;
          set({
            conversations: [],
            loadingConversations: true,
            activeId: null,
            sessions: {},
          });
        },

        setEnableThinking(enableThinking) {
          set({ enableThinking });
        },

        setReasoningEffort(reasoningEffort) {
          set({ reasoningEffort });
        },

        selectConversation(id) {
          if (id === get().activeId) return;
          activateConversation(id);
        },

        async createConversation(preserveDraft = false) {
          try {
            const conv = await api.createConversation();
            set((state) => ({
              conversations: [conv, ...state.conversations.filter((c) => c.id !== conv.id)],
            }));
            const draftBucket = get().sessions[DRAFT_KEY];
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
            toast.error(formatUserError(err, "创建会话失败"));
            return null;
          }
        },

        async ensureConversationId() {
          if (get().activeId) return get().activeId;
          if (creatingConvPromise) return creatingConvPromise;
          const pending = get()
            .createConversation(true)
            .then((created) => created?.id ?? null)
            .finally(() => {
              if (creatingConvPromise === pending) creatingConvPromise = null;
            });
          creatingConvPromise = pending;
          return pending;
        },

        async renameConversation(id, title) {
          const trimmed = title.trim();
          if (!trimmed) return false;
          try {
            await api.renameConversation(id, trimmed);
            set((state) => ({
              conversations: state.conversations.map((c) =>
                c.id === id ? { ...c, title: trimmed } : c,
              ),
            }));
            toast.success("已更新会话标题");
            return true;
          } catch (err) {
            toast.error(formatUserError(err, "重命名会话失败"));
            return false;
          }
        },

        async deleteConversation(id) {
          try {
            await api.deleteConversation(id);
            const nextList = get().conversations.filter((c) => c.id !== id);
            set((state) => {
              const nextSessions = { ...state.sessions };
              delete nextSessions[id];
              return { conversations: nextList, sessions: nextSessions };
            });
            if (get().activeId === id) {
              activateConversation(nextList[0]?.id ?? null);
            }
            toast.success("已删除会话");
          } catch (err) {
            if (err instanceof ApiError && err.status === 409) {
              toast.error("该会话正在生成回答，请先停止生成后再删除");
              return;
            }
            toast.error(formatUserError(err, "删除会话失败"));
          }
        },

        async refreshOutputs(conversationId = get().activeId, markNew = false) {
          if (!conversationId || get().activeId !== conversationId) return;
          outputsAbort?.abort();
          const ctrl = new AbortController();
          outputsAbort = ctrl;
          updateSession(conversationId, (s) => ({ ...s, loadingOutputs: true, outputError: null }));
          try {
            const rows = (await api.listOutputs(conversationId, ctrl.signal)) ?? [];
            if (ctrl.signal.aborted) return;
            updateSession(conversationId, (s) => {
              const known = new Set(s.outputs.map((item) => item.name));
              let nextNew = s.newOutputPaths;
              if (markNew && s.outputsLoaded) {
                const added = rows
                  .filter((item) => !known.has(item.name))
                  .map((item) => item.name);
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
                outputError: formatUserError(err, "加载产物失败"),
              }));
            }
          } finally {
            if (outputsAbort === ctrl) {
              outputsAbort = null;
              updateSession(conversationId, (s) => ({ ...s, loadingOutputs: false }));
            }
          }
        },

        clearOutputNewFlag(name) {
          const convId = get().activeId;
          if (!convId) return;
          updateSession(convId, (s) => {
            if (!s.newOutputPaths.has(name)) return s;
            const next = new Set(s.newOutputPaths);
            next.delete(name);
            return { ...s, newOutputPaths: next };
          });
        },

        async sendMessage(blocksToSend) {
          const input = buildInputContentBlocks(blocksToSend);
          if (input.length === 0) return false;

          const convId = await get().ensureConversationId();
          if (!convId || get().sessions[convId]?.activeRun) return false;

          const now = new Date().toISOString();
          const draftTurnId = get().sessions[convId]?.draftTurnId ?? 0;
          const userClientId = nextClientId("user");
          const assistantClientId = nextClientId("assistant");
          const optimisticContent = buildOptimisticUserContent(blocksToSend);

          const optimisticUser: ChatMessageItem = {
            id: 0,
            turn_id: draftTurnId,
            clientId: userClientId,
            role: "user",
            content: extractCopyText(optimisticContent),
            contentBlocks: optimisticContent,
            status: "completed",
            localOnly: true,
            created_at: now,
          };

          const optimisticAssistant: ChatMessageItem = {
            id: 0,
            turn_id: draftTurnId,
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
              assistantClientId,
              ended: false,
              cancelRequested: false,
            },
          }));
          setConversationActiveRun(convId, makePendingRunBrief("send", now));

          try {
            const { enableThinking, reasoningEffort } = get();
            const run = await api.startRun(convId, {
              action: "send",
              content: input,
              reasoning: buildReasoning(enableThinking, reasoningEffort),
              ...(draftTurnId > 0 ? { turn_id: draftTurnId } : {}),
            });
            finalizeStartedRun(convId, run, "send", assistantClientId, userClientId);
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
            toast.error(formatUserError(err, "发送消息失败"));
            return false;
          }
        },

        async retryMessage(assistantClientId, mode) {
          const convId = get().activeId;
          if (!convId) return;
          const session = get().sessions[convId];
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
            await get().sendMessage(
              draftBlocksFromUserContent(prevUser.contentBlocks, prevUser.content),
            );
            return;
          }

          const action: "resume" | "regenerate" =
            mode ?? (isIncompleteStatus(targetMsg.status) ? "resume" : "regenerate");
          const targetTurnId = targetMsg.turn_id;
          if (!targetTurnId) return;

          const now = new Date().toISOString();
          updateSession(convId, (s) => ({
            ...s,
            messages: s.messages.map((m) =>
              m.clientId === assistantClientId ? resetAssistantMessageForRun(m) : m,
            ),
            activeRun: {
              id: null,
              assistantClientId,
              ended: false,
              cancelRequested: false,
              restoreOnError: targetMsg,
            },
          }));
          setConversationActiveRun(convId, makePendingRunBrief(action, now));

          try {
            const { enableThinking, reasoningEffort } = get();
            const run = await api.startRun(convId, {
              action,
              reasoning: buildReasoning(enableThinking, reasoningEffort),
              turn_id: targetTurnId,
            });
            finalizeStartedRun(convId, run, action, assistantClientId);
          } catch (err) {
            setConversationActiveRun(convId, null);
            updateSession(convId, (s) => ({
              ...s,
              activeRun: null,
              messages: s.messages.map((m) => (m.clientId === assistantClientId ? targetMsg : m)),
            }));
            toast.error(
              formatUserError(
                err,
                action === "resume" ? "继续执行失败" : "重新生成失败",
              ),
            );
          }
        },

        stopGeneration() {
          const convId = get().activeId;
          if (!convId) return;
          const activeRun = get().sessions[convId]?.activeRun;
          if (!activeRun) return;
          patchActiveRun(convId, activeRun.id, { cancelRequested: true });
          if (activeRun.id) cancelRunWithToast(activeRun.id);
        },

        refreshContextUsage,

        setDraftBlocks(next) {
          const key = get().activeId ?? DRAFT_KEY;
          updateSession(key, (s) => {
            const resolved = typeof next === "function" ? next(s.draftBlocks) : next;
            return resolved === s.draftBlocks ? s : { ...s, draftBlocks: resolved };
          });
        },

        setDraftText(text) {
          const key = get().activeId ?? DRAFT_KEY;
          updateSession(key, (s) => {
            if (!s.draftBlocks.some((b) => b.type !== "text")) {
              return { ...s, draftBlocks: createDraftFromText(text) };
            }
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

        setDraftTurnId(conversationId, turnId) {
          updateSession(conversationId, (s) => ({ ...s, draftTurnId: turnId }));
        },

        insertAttachment(conversationId, attachment, target) {
          let focusBlockId = "";
          updateSession(conversationId, (s) => {
            const inserted = insertAttachmentIntoDraft(s.draftBlocks, attachment, target);
            focusBlockId = inserted.focusBlockId;
            return { ...s, draftBlocks: inserted.blocks };
          });
          return focusBlockId;
        },
      };
    },
    {
      name: "mentorly_chat_prefs",
      storage: createJSONStorage(safeLocalStorage),
      partialize: (state) => ({
        enableThinking: state.enableThinking,
        reasoningEffort: state.reasoningEffort,
      }),
      merge: (persisted, current) => {
        const raw = persisted as Partial<ChatStoreState> | undefined;
        return {
          ...current,
          enableThinking: Boolean(raw?.enableThinking),
          reasoningEffort: isReasoningEffort(raw?.reasoningEffort)
            ? raw.reasoningEffort
            : DEFAULT_REASONING_EFFORT,
        };
      },
    },
  ),
);
