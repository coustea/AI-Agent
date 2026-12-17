import { useCallback, useEffect, useRef, useState } from "react";
import { toast } from "sonner";

import { useRunCoordinator } from "@/hooks/useRunCoordinator";
import { api, ApiError } from "@/lib/api";
import {
  applySessionUpdate,
  createEmptySession,
  DRAFT_KEY,
  EMPTY_SESSION,
  getDraftSession,
  INITIAL_EMPTY_DRAFT_BLOCKS,
  nextClientId,
  resetAssistantMessageForRun,
  toClientMessages,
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
import { extractCopyText, isIncompleteStatus } from "@/lib/messageTimeline";
import type {
  ActiveRunBrief,
  Attachment,
  ChatMessageItem,
  ComposerDraftBlock,
  ContextEventData,
  Conversation,
  RunAction,
} from "@/types/api";

const THINKING_STORAGE_KEY = "mentorly_enable_thinking";

function readInitialThinking(): boolean {
  try {
    return localStorage.getItem(THINKING_STORAGE_KEY) === "true";
  } catch {
    return false;
  }
}

function makePendingRunBrief(action: RunAction, createdAt: string): ActiveRunBrief {
  return { id: "", status: "queued", action, created_at: createdAt };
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
  const loadAbortRef = useRef<AbortController | null>(null);
  const outputsAbortRef = useRef<AbortController | null>(null);
  const creatingConvRef = useRef<Promise<string | null> | null>(null);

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

  const updateConversations = useCallback(
    (updater: Conversation[] | ((prev: Conversation[]) => Conversation[])) => {
      setConversations((prev) => {
        const next = typeof updater === "function" ? updater(prev) : updater;
        if (next === prev) return prev;
        conversationsRef.current = next;
        return next;
      });
    },
    [],
  );

  /** 模型切换影响整个进程的后续运行与上下文窗口；刷新已加载会话的窗口显示。 */
  const applyContextWindow = useCallback(
    (contextWindow: number) => {
      if (!Number.isFinite(contextWindow) || contextWindow <= 0) return;
      updateConversations((prev) => {
        let changed = false;
        const next = prev.map((conversation) => {
          if (conversation.context_window === contextWindow) return conversation;
          changed = true;
          return { ...conversation, context_window: contextWindow };
        });
        return changed ? next : prev;
      });
    },
    [updateConversations],
  );

  const setConversationActiveRun = useCallback(
    (convId: string, activeRun: ActiveRunBrief | null, title?: string) => {
      updateConversations((prev) => {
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
        return changed ? next : prev;
      });
    },
    [updateConversations],
  );

  const patchConversationContext = useCallback(
    (convId: string, data: ContextEventData) => {
      updateConversations((prev) =>
        prev.map((c) =>
          c.id === convId
            ? {
                ...c,
                context_tokens: data.context_tokens,
                context_window: data.context_window || c.context_window,
                context_breakdown: data.context_breakdown ?? c.context_breakdown,
              }
            : c,
        ),
      );
    },
    [updateConversations],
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

  const loadConversations = useCallback(
    async (showErrorToast = false) => {
      try {
        const list = (await api.listConversations(50)) ?? [];
        updateConversations(list);
        return list;
      } catch (err) {
        if (showErrorToast) {
          toast.error(err instanceof Error ? err.message : "加载会话列表失败");
        }
        return null;
      } finally {
        setLoadingConversations(false);
      }
    },
    [updateConversations],
  );

  // loadMessages 仅负责拉取历史并合并；若需挂接远端运行由调用方统一协调。
  const loadMessages = useCallback(
    async (conversationId: string): Promise<void> => {
      loadAbortRef.current?.abort();
      const ctrl = new AbortController();
      loadAbortRef.current = ctrl;
      updateSession(conversationId, (s) => ({ ...s, loadingMessages: true }));
      try {
        const rows = (await api.listMessages(conversationId, ctrl.signal)) ?? [];
        if (ctrl.signal.aborted) return;
        updateSession(conversationId, (s) => ({
          ...s,
          messages: toClientMessages(rows, s.messages),
          loaded: true,
          loadingMessages: false,
          needsReload: false,
        }));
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
    [updateSession],
  );

  const coordinator = useRunCoordinator({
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
  });
  const {
    attachDetailStream,
    abortDetailStream,
    prepareAndAttachRemoteRun,
    finalizeStartedRun,
    stopGeneration,
    startUserStatusStream,
  } = coordinator;

  const loadAndAttachIfNeeded = useCallback(
    async (conversationId: string) => {
      await loadMessages(conversationId);
      const remoteRun = conversationsRef.current.find((c) => c.id === conversationId)?.active_run;
      if (
        activeIdRef.current === conversationId &&
        remoteRun &&
        remoteRun.id &&
        !sessionsRef.current[conversationId]?.activeRun
      ) {
        prepareAndAttachRemoteRun(conversationId, remoteRun);
      }
    },
    [loadMessages, prepareAndAttachRemoteRun],
  );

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
        void loadAndAttachIfNeeded(id);
        void refreshOutputs(id, Boolean(s?.needsReload));
        return;
      }

      if (remoteRun && remoteRun.id) {
        prepareAndAttachRemoteRun(id, remoteRun);
      }
      if (!s.outputsLoaded) void refreshOutputs(id, false);
    },
    [
      abortDetailStream,
      attachDetailStream,
      loadAndAttachIfNeeded,
      prepareAndAttachRemoteRun,
      refreshOutputs,
    ],
  );

  useEffect(() => {
    let active = true;
    void loadConversations(true).then((list) => {
      if (!active || !list) return;
      if (!activeIdRef.current && list[0]) {
        activateConversation(list[0].id);
      }
    });

    const statusCtrl = new AbortController();
    startUserStatusStream(statusCtrl.signal);

    return () => {
      active = false;
      statusCtrl.abort();
      loadAbortRef.current?.abort();
      outputsAbortRef.current?.abort();
      abortDetailStream();
    };
  }, [abortDetailStream, activateConversation, loadConversations, startUserStatusStream]);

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
        updateConversations((prev) => [conv, ...prev.filter((c) => c.id !== conv.id)]);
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
    [activateConversation, updateConversations, updateSession],
  );

  /** 单飞锁确保上传附件与发送消息并发时不会重复创建两个空会话。 */
  const ensureConversationId = useCallback(async (): Promise<string | null> => {
    if (activeIdRef.current) return activeIdRef.current;
    if (creatingConvRef.current) return creatingConvRef.current;
    const pending = createConversation(true)
      .then((created) => created?.id ?? null)
      .finally(() => {
        if (creatingConvRef.current === pending) {
          creatingConvRef.current = null;
        }
      });
    creatingConvRef.current = pending;
    return pending;
  }, [createConversation]);

  const renameConversation = useCallback(
    async (id: string, title: string): Promise<boolean> => {
      const trimmed = title.trim();
      if (!trimmed) return false;
      try {
        await api.renameConversation(id, trimmed);
        updateConversations((prev) =>
          prev.map((c) => (c.id === id ? { ...c, title: trimmed } : c)),
        );
        toast.success("已更新会话标题");
        return true;
      } catch (err) {
        toast.error(err instanceof Error ? err.message : "重命名会话失败");
        return false;
      }
    },
    [updateConversations],
  );

  const deleteConversation = useCallback(
    async (id: string) => {
      try {
        await api.deleteConversation(id);
        const nextList = conversationsRef.current.filter((c) => c.id !== id);
        updateConversations(nextList);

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
    [activateConversation, updateConversations],
  );

  const sendMessage = useCallback(
    async (blocksToSend: ComposerDraftBlock[]): Promise<boolean> => {
      const input = buildInputContentBlocks(blocksToSend);
      if (input.length === 0) return false;

      const convId = await ensureConversationId();
      if (!convId || sessionsRef.current[convId]?.activeRun) return false;

      const now = new Date().toISOString();
      const userClientId = nextClientId("user");
      const assistantClientId = nextClientId("assistant");
      const optimisticContent = buildOptimisticUserContent(blocksToSend);

      const optimisticUser: ChatMessageItem = {
        id: 0,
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
      setConversationActiveRun(convId, makePendingRunBrief("send", now));

      try {
        const run = await api.startRun(convId, {
          action: "send",
          content: input,
          enable_thinking: enableThinkingRef.current,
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
        toast.error(err instanceof Error ? err.message : "发送消息失败");
        return false;
      }
    },
    [ensureConversationId, finalizeStartedRun, setConversationActiveRun, updateSession],
  );

  const retryMessage = useCallback(
    async (assistantClientId: string, mode?: "resume" | "regenerate") => {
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

      const action: "resume" | "regenerate" =
        mode ?? (isIncompleteStatus(targetMsg.status) ? "resume" : "regenerate");

      const now = new Date().toISOString();
      updateSession(convId, (s) => ({
        ...s,
        messages: s.messages.map((m) =>
          m.clientId === assistantClientId ? resetAssistantMessageForRun(m) : m,
        ),
        activeRun: {
          id: null,
          action,
          status: "queued",
          assistantClientId,
          lastCursor: 0,
          doneReceived: false,
          cancelRequested: false,
          // 续跑与重生成均保留原回答用于失败回滚，避免中途断连丢失既有半截内容。
          restoreOnError: targetMsg,
        },
      }));
      setConversationActiveRun(convId, makePendingRunBrief(action, now));

      try {
        const run = await api.startRun(convId, {
          action,
          enable_thinking: enableThinkingRef.current,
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
          err instanceof Error ? err.message : action === "resume" ? "继续执行失败" : "重新生成失败",
        );
      }
    },
    [finalizeStartedRun, sendMessage, setConversationActiveRun, updateSession],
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
  const activeAssistant = activeSession.activeRun
    ? activeSession.messages.find((message) => message.clientId === activeSession.activeRun?.assistantClientId)
    : undefined;

  return {
    conversations,
    loadingConversations,
    activeId,
    activeConversation,
    messages: activeSession.messages,
    loadingMessages: activeSession.loadingMessages,
    streaming: Boolean(activeSession.activeRun),
    compacting: activeAssistant?.blocks?.some((block) =>
      block.type === "compaction" && block.progress.state === "running",
    ) ?? false,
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
    ensureConversationId,
    enableThinking,
    setEnableThinking,
    applyContextWindow,
    selectConversation,
    createConversation,
    renameConversation,
    deleteConversation,
    sendMessage,
    retryMessage,
    stopGeneration,
  };
}
