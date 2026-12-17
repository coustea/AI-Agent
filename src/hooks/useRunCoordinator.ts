import { useCallback, useRef, type MutableRefObject } from "react";
import { toast } from "sonner";

import { api } from "@/lib/api";
import {
  DRAFT_KEY,
  isActiveStatus,
  nextClientId,
  resetAssistantMessageForRun,
  type ActiveRunState,
  type ConversationSession,
} from "@/lib/chatSession";
import {
  appendText,
  appendThinking,
  clearModelProgress,
  closeOpenThinking,
  extractCopyText,
  finalizeBlocks,
  updateProgress,
  updateTimelineProgress,
} from "@/lib/messageTimeline";
import { streamRun, streamUserRunEvents } from "@/lib/sse";
import type {
  ActiveRunBrief,
  AgentRun,
  ChatMessageItem,
  ContextEventData,
  Conversation,
  MessageEventData,
  RunAction,
  ThinkingEventData,
  UserRunSnapshotEvent,
  UserRunStatusEvent,
} from "@/types/api";

interface UseRunCoordinatorDeps {
  sessionsRef: MutableRefObject<Record<string, ConversationSession>>;
  activeIdRef: MutableRefObject<string | null>;
  conversationsRef: MutableRefObject<Conversation[]>;
  updateSession: (key: string, updater: (prev: ConversationSession) => ConversationSession) => void;
  updateConversations: (updater: Conversation[] | ((prev: Conversation[]) => Conversation[])) => void;
  patchConversationContext: (convId: string, data: ContextEventData) => void;
  setConversationActiveRun: (convId: string, activeRun: ActiveRunBrief | null, title?: string) => void;
  loadMessages: (convId: string) => Promise<void>;
  loadConversations: (showErrorToast?: boolean) => Promise<Conversation[] | null>;
  refreshOutputs: (convId?: string | null, markNew?: boolean) => Promise<void>;
}

type StreamChunk =
  | { kind: "thinking"; data: ThinkingEventData }
  | { kind: "message"; data: MessageEventData };

function cancelRunWithToast(runId: string): void {
  void api.cancelRun(runId).catch((err: unknown) => {
    toast.error(err instanceof Error ? err.message : "停止任务失败");
  });
}

/**
 * 统一协调用户级全局运行状态 SSE 与单会话详情 SSE（含 rAF 分片合批、断点恢复与取消回收），
 * 消除循环 ref 桥接与原地修改 activeRun 的竞态隐患。
 */
export function useRunCoordinator({
  sessionsRef,
  activeIdRef,
  conversationsRef,
  updateSession,
  updateConversations,
  patchConversationContext,
  setConversationActiveRun,
  loadMessages,
  loadConversations,
  refreshOutputs,
}: UseRunCoordinatorDeps) {
  const detailAbortRef = useRef<{ convId: string; runId: string; ctrl: AbortController } | null>(null);

  const abortDetailStream = useCallback(() => {
    detailAbortRef.current?.ctrl.abort();
    detailAbortRef.current = null;
  }, []);

  const isWatchingRun = useCallback((convId: string, runId: string): boolean => {
    return detailAbortRef.current?.convId === convId && detailAbortRef.current?.runId === runId;
  }, []);

  const patchActiveRun = useCallback(
    (convId: string, runId: string | null, patch: Partial<ActiveRunState>) => {
      updateSession(convId, (s) => {
        if (!s.activeRun) return s;
        if (runId !== null && s.activeRun.id !== runId) return s;
        return { ...s, activeRun: { ...s.activeRun, ...patch } };
      });
    },
    [updateSession],
  );

  const onRunCompleted = useCallback(
    async (convId: string) => {
      await Promise.all([
        loadMessages(convId),
        loadConversations(false),
        refreshOutputs(convId, true),
      ]);
    },
    [loadConversations, loadMessages, refreshOutputs],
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
          for (const chunk of batch) {
            if (chunk.data.text) {
              progress = clearModelProgress(progress, chunk.data.call_id);
            }
            blocks =
              chunk.kind === "thinking"
                ? appendThinking(blocks, chunk.data)
                : appendText(blocks, chunk.data);
          }
          return { ...m, blocks, progress };
        }, allowAfterAbort);
      };

      const scheduleChunk = (chunk: StreamChunk) => {
        pendingChunks.push(chunk);
        if (chunk.data.reset || typeof requestAnimationFrame !== "function") {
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
                cancelRunWithToast(openedId);
              }
              updateAssistant((m) => ({ ...m, run_id: openedId, localOnly: false }));
            },
            onProgress(data) {
              flushChunks();
              updateAssistant((m) => ({
                ...m,
                progress:
                  data.phase === "tool"
                    ? clearModelProgress(m.progress, undefined)
                    : updateProgress(m.progress, data),
                blocks: updateTimelineProgress(m.blocks ?? [], data),
              }));
            },
            onThinking(data) {
              scheduleChunk({ kind: "thinking", data });
            },
            onMessage(data) {
              scheduleChunk({ kind: "message", data });
            },
            onUsage(data) {
              // 事件载荷直接是 ModelGate 按 run_id 聚合的 RunUsage，不再保留单次调用副本。
              updateAssistant((m) => ({ ...m, usage: data.usage }));
            },
            onContext(data) {
              patchConversationContext(convId, data);
            },
            onError(data) {
              flushChunks();
              streamError = data.message;
              updateAssistant((m) => ({
                ...m,
                blocks: closeOpenThinking(m.blocks ?? []),
                errorMessage: data.message,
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
              patchActiveRun(convId, runId, { doneReceived: true });
              patchConversationContext(convId, data);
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
                  usage: {
                    input_tokens: data.input_tokens ?? null,
                    output_tokens: data.output_tokens ?? null,
                    total_tokens: data.total_tokens ?? null,
                    cached_tokens: data.cached_tokens ?? null,
                    model_calls: data.model_calls ?? null,
                    pending_calls: data.pending_calls ?? null,
                    unknown_calls: data.unknown_calls ?? null,
                    complete: data.usage_complete,
                    usage_source: data.usage_source,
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
              patchActiveRun(convId, runId, { lastCursor: cursor });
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
          await onRunCompleted(convId);
        }
      } catch (err) {
        if (ctrl.signal.aborted) return;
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
            };
          }),
        }));
        toast.error(errMsg);
        if (activeIdRef.current === convId) {
          void refreshOutputs(convId, true);
        }
      } finally {
        flushChunks(ctrl.signal.aborted);
        if (!ctrl.signal.aborted) {
          updateAssistant((m) => ({ ...m, progress: undefined }));
        }
        if (detailAbortRef.current?.ctrl === ctrl) {
          detailAbortRef.current = null;
        }
      }
    },
    [
      abortDetailStream,
      activeIdRef,
      onRunCompleted,
      patchActiveRun,
      patchConversationContext,
      refreshOutputs,
      sessionsRef,
      setConversationActiveRun,
      updateSession,
    ],
  );

  const prepareAndAttachRemoteRun = useCallback(
    (convId: string, brief: ActiveRunBrief) => {
      const existing = sessionsRef.current[convId]?.activeRun;
      if (existing) {
        if (existing.id === null || existing.id === brief.id) {
          patchActiveRun(convId, existing.id, { id: brief.id, status: brief.status });
          if (activeIdRef.current === convId) {
            void attachDetailStream(convId, brief.id);
          }
        }
        return;
      }

      updateSession(convId, (s) => {
        const last = s.messages[s.messages.length - 1];
        if ((brief.action === "regenerate" || brief.action === "resume") && last?.role === "assistant") {
          const updatedMessages = s.messages.map((m, idx) =>
            idx === s.messages.length - 1 ? resetAssistantMessageForRun(m, brief.id) : m,
          );
          return {
            ...s,
            messages: updatedMessages,
            activeRun: {
              id: brief.id,
              action: brief.action,
              status: brief.status,
              assistantClientId: last.clientId,
              lastCursor: 0,
              doneReceived: false,
              cancelRequested: false,
              // regenerate 与 resume 均保留旧消息回滚快照，防止流中断把已有半截回答清空。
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
        void attachDetailStream(convId, brief.id);
      }
    },
    [activeIdRef, attachDetailStream, patchActiveRun, sessionsRef, updateSession],
  );

  const finalizeStartedRun = useCallback(
    (
      convId: string,
      run: AgentRun,
      action: RunAction,
      assistantClientId: string,
      userClientId?: string,
    ) => {
      const existingRun = sessionsRef.current[convId]?.activeRun;
      const cancelRequested = Boolean(existingRun?.cancelRequested);
      const nextStatus = run.status === "running" ? "running" : "queued";
      updateSession(convId, (s) => ({
        ...s,
        messages: s.messages.map((m) => {
          if (m.clientId === assistantClientId) {
            return { ...m, localOnly: false, run_id: run.id };
          }
          if (userClientId && m.clientId === userClientId) {
            return { ...m, localOnly: false };
          }
          return m;
        }),
        activeRun: s.activeRun ? { ...s.activeRun, id: run.id, status: nextStatus } : null,
      }));
      if (existingRun) {
        setConversationActiveRun(convId, {
          id: run.id,
          status: nextStatus,
          action,
          created_at: run.created_at,
        });
      }
      if (cancelRequested) cancelRunWithToast(run.id);
      if (existingRun && activeIdRef.current === convId) {
        void attachDetailStream(convId, run.id);
      }
    },
    [activeIdRef, attachDetailStream, sessionsRef, setConversationActiveRun, updateSession],
  );

  const stopGeneration = useCallback(() => {
    const convId = activeIdRef.current;
    if (!convId) return;
    const activeRun = sessionsRef.current[convId]?.activeRun;
    if (!activeRun) return;
    patchActiveRun(convId, activeRun.id, { cancelRequested: true });
    if (activeRun.id) cancelRunWithToast(activeRun.id);
  }, [activeIdRef, patchActiveRun, sessionsRef]);

  const startUserStatusStream = useCallback(
    (signal: AbortSignal) => {
      const handleSnapshot = (data: UserRunSnapshotEvent) => {
        const byConv = new Map(data.runs.map((r) => [r.conversation_id, r]));
        updateConversations((prev) =>
          prev.map((c) => {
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
          }),
        );

        for (const [convId, s] of Object.entries(sessionsRef.current)) {
          if (convId === DRAFT_KEY || !s.activeRun || s.activeRun.id === null) continue;
          if (byConv.has(convId) || isWatchingRun(convId, s.activeRun.id)) continue;
          updateSession(convId, (prev) => ({ ...prev, activeRun: null, needsReload: true }));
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

          const session = sessionsRef.current[convId];
          if (
            session?.activeRun ||
            (activeIdRef.current === convId && session?.loaded && !session.loadingMessages)
          ) {
            prepareAndAttachRemoteRun(convId, brief);
          }
          return;
        }

        setConversationActiveRun(convId, null);
        if (isWatchingRun(convId, event.run_id)) return;

        const session = sessionsRef.current[convId];
        if (session?.activeRun && (session.activeRun.id === null || session.activeRun.id === event.run_id)) {
          updateSession(convId, (s) => ({ ...s, activeRun: null, needsReload: true }));
        } else if (session?.loaded) {
          updateSession(convId, (s) => ({ ...s, needsReload: true }));
        }

        if (activeIdRef.current === convId) {
          void onRunCompleted(convId);
        } else {
          if (event.status === "failed") {
            const title = conversationsRef.current.find((c) => c.id === convId)?.title || "会话";
            toast.error(`「${title}」生成失败：${event.error || "未知错误"}`);
          }
          void loadConversations(false);
        }
      };

      void streamUserRunEvents(
        { onSnapshot: handleSnapshot, onStatus: handleStatus },
        signal,
      ).catch((err: unknown) => {
        if (!signal.aborted) {
          console.error("用户状态流异常终止", err);
        }
      });
    },
    [
      activeIdRef,
      conversationsRef,
      isWatchingRun,
      loadConversations,
      loadMessages,
      onRunCompleted,
      prepareAndAttachRemoteRun,
      refreshOutputs,
      sessionsRef,
      setConversationActiveRun,
      updateConversations,
      updateSession,
    ],
  );

  return {
    attachDetailStream,
    abortDetailStream,
    prepareAndAttachRemoteRun,
    finalizeStartedRun,
    stopGeneration,
    startUserStatusStream,
  };
}
