import { useCallback, useEffect, useRef, useState } from "react";
import { toast } from "sonner";

import { api, ApiError } from "@/lib/api";
import {
  appendText,
  appendThinking,
  blocksFromApiMessage,
  closeOpenThinking,
  extractCopyText,
  finalizeBlocks,
  updateTool,
  updateProgress,
} from "@/lib/messageBlocks";
import { streamNewRun, streamRun, type StreamHandlers } from "@/lib/sse";
import type {
  AttachmentBrief,
  ChatMessageItem,
  ContextEventData,
  Conversation,
  CommandExecution,
  Message,
} from "@/types/api";

let clientIdSeq = 0;
function nextClientId(prefix: string): string {
  clientIdSeq += 1;
  return `${prefix}-${Date.now()}-${clientIdSeq}`;
}

function toClientMessages(rows: Message[]): ChatMessageItem[] {
  return rows.map((m) => {
    const { blocks: _apiBlocks, ...rest } = m;
    return {
      ...rest,
      clientId: `msg-${m.id}`,
      blocks: blocksFromApiMessage(m),
    };
  });
}

const WORKSPACE_MUTATING_TOOLS = new Set(["write_file", "edit_file", "execute", "task"]);
const THINKING_STORAGE_KEY = "mentorly_enable_thinking";

function readInitialThinking(): boolean {
  try {
    return localStorage.getItem(THINKING_STORAGE_KEY) === "true";
  } catch {
    return false;
  }
}

export function useChat() {
  const [conversations, setConversations] = useState<Conversation[]>([]);
  const [loadingConversations, setLoadingConversations] = useState(true);
  const [activeId, setActiveId] = useState<string | null>(null);
  const [messages, setMessages] = useState<ChatMessageItem[]>([]);
  const [loadingMessages, setLoadingMessages] = useState(false);
  const [streaming, setStreaming] = useState(false);
  const [executions, setExecutions] = useState<CommandExecution[]>([]);
  const stopControlRef = useRef<{ id: string | null; requested: boolean } | null>(null);
  const [workspaceVersion, setWorkspaceVersion] = useState(0);
  const [enableThinking, setEnableThinkingState] = useState<boolean>(readInitialThinking);

  const streamAbortRef = useRef<AbortController | null>(null);
  const loadAbortRef = useRef<AbortController | null>(null);
  const activeIdRef = useRef<string | null>(null);
  const conversationsRef = useRef<Conversation[]>([]);
  const messagesRef = useRef<ChatMessageItem[]>([]);
  const enableThinkingRef = useRef<boolean>(enableThinking);

  activeIdRef.current = activeId;
  conversationsRef.current = conversations;
  messagesRef.current = messages;
  enableThinkingRef.current = enableThinking;

  const setEnableThinking = useCallback((next: boolean | ((prev: boolean) => boolean)) => {
    setEnableThinkingState((prev) => {
      const resolved = typeof next === "function" ? next(prev) : next;
      try {
        localStorage.setItem(THINKING_STORAGE_KEY, String(resolved));
      } catch {
        // 浏览器禁用本地存储时仅保持内存态
      }
      return resolved;
    });
  }, []);

  const abortStream = useCallback(() => {
    streamAbortRef.current?.abort();
    streamAbortRef.current = null;
    stopControlRef.current = null;
    setExecutions([]);
    setStreaming(false);
  }, []);

  const loadMessages = useCallback(async (conversationId: string) => {
    loadAbortRef.current?.abort();
    const ctrl = new AbortController();
    loadAbortRef.current = ctrl;
    setLoadingMessages(true);
    try {
      const rows = (await api.listMessages(conversationId, ctrl.signal)) ?? [];
      if (!ctrl.signal.aborted) {
        setMessages(toClientMessages(rows));
      }
    } catch (err) {
      if ((err as Error).name === "AbortError") return;
      toast.error(err instanceof Error ? err.message : "加载消息失败");
      setMessages([]);
    } finally {
      if (loadAbortRef.current === ctrl) {
        setLoadingMessages(false);
      }
    }
  }, []);

  const activateConversation = useCallback(
    (id: string | null, shouldLoad: boolean) => {
      loadAbortRef.current?.abort();
      activeIdRef.current = id;
      setActiveId(id);
      if (!id || !shouldLoad) {
        setMessages([]);
        setLoadingMessages(false);
        return;
      }
      void loadMessages(id);
    },
    [loadMessages],
  );

  const loadConversations = useCallback(
    async (selectFirstIfEmpty = false) => {
      try {
        const list = (await api.listConversations(50)) ?? [];
        setConversations(list);
        if (selectFirstIfEmpty && !activeIdRef.current && list[0]) {
          activateConversation(list[0].id, true);
        }
      } catch (err) {
        toast.error(err instanceof Error ? err.message : "加载会话列表失败");
      } finally {
        setLoadingConversations(false);
      }
    },
    [activateConversation],
  );

  useEffect(() => {
    void loadConversations(true);
    return () => {
      loadAbortRef.current?.abort();
      streamAbortRef.current?.abort();
    };
  }, [loadConversations]);

  const selectConversation = useCallback(
    (id: string) => {
      abortStream();
      activateConversation(id, true);
    },
    [abortStream, activateConversation],
  );

  const createConversation = useCallback(async (): Promise<Conversation | null> => {
    abortStream();
    try {
      const conv = await api.createConversation();
      setConversations((prev) => [conv, ...prev.filter((c) => c.id !== conv.id)]);
      activateConversation(conv.id, false);
      return conv;
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "创建会话失败");
      return null;
    }
  }, [abortStream, activateConversation]);

  const renameConversation = useCallback(async (id: string, title: string) => {
    const trimmed = title.trim();
    if (!trimmed) return;
    await api.renameConversation(id, trimmed);
    setConversations((prev) =>
      prev.map((c) => (c.id === id ? { ...c, title: trimmed } : c)),
    );
    toast.success("已更新会话标题");
  }, []);

  const deleteConversation = useCallback(
    async (id: string) => {
      try {
        await api.deleteConversation(id);
        const next = conversationsRef.current.filter((c) => c.id !== id);
        setConversations(next);
        if (activeIdRef.current === id) {
          abortStream();
          activateConversation(next[0]?.id ?? null, Boolean(next[0]));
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
    [abortStream, activateConversation],
  );

  const stopGeneration = useCallback(() => {
    const control = stopControlRef.current;
    if (!control) return;
    control.requested = true;
    if (control.id) {
      void api.cancelRun(control.id).catch((err: unknown) => {
        toast.error(err instanceof Error ? err.message : "停止任务失败");
      });
    }
  }, []);

  const runAssistantStream = useCallback(
    async (
      convId: string,
      assistantClientId: string,
      executeStream: (handlers: StreamHandlers, signal: AbortSignal) => Promise<void>,
      options: {
        onOpen?: () => void;
        restoreOnPreOpenError?: ChatMessageItem;
        fallbackError: string;
      },
    ): Promise<boolean> => {
      setStreaming(true);
      setExecutions([]);
      const control = { id: null as string | null, requested: false };
      stopControlRef.current = control;
      const ctrl = new AbortController();
      streamAbortRef.current = ctrl;
      let receivedDone = false;
      let streamError = "生成流提前结束，结果尚未确认保存";

      const updateAssistant = (updater: (msg: ChatMessageItem) => ChatMessageItem) => {
        if (activeIdRef.current !== convId || ctrl.signal.aborted) return;
        setMessages((prev) =>
          prev.map((m) => (m.clientId === assistantClientId ? updater(m) : m)),
        );
      };

      const patchConversationContext = (data: ContextEventData) => {
        setConversations((prev) =>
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
      };

      try {
        await executeStream(
          {
            onOpen(runId) {
              control.id = runId;
              // 停止意图属于本次运行，即使启动期间切走页面也要兑现。
              if (control.requested) void api.cancelRun(runId).catch((err: unknown) => {
                toast.error(err instanceof Error ? err.message : "停止任务失败");
              });
              if (ctrl.signal.aborted || activeIdRef.current !== convId) return;
              options.onOpen?.();
            },
            onExecution(data) {
              if (ctrl.signal.aborted || activeIdRef.current !== convId) return;
              setExecutions((prev) => [...prev.filter((item) => item.id !== data.id), data]);
            },
            onProgress(data) {
              updateAssistant((m) => ({ ...m, progress: updateProgress(m.progress, data),
                blocks: updateTool(m.blocks ?? [], data) }));
              if (data.phase === "tool" && data.state !== "running" && WORKSPACE_MUTATING_TOOLS.has(data.name)) {
                setWorkspaceVersion(v => v + 1);
              }
            },
            onThinking(data) {
              updateAssistant((m) => ({
                ...m,
                blocks: appendThinking(m.blocks ?? [], data),
              }));
            },
            onMessage(data) {
              updateAssistant((m) => {
                const blocks = appendText(m.blocks ?? [], data);
                return {
                  ...m,
                  blocks,
                  content: extractCopyText(blocks),
                };
              });
            },
            onContext(data) {
              patchConversationContext(data);
            },
            onError(data) {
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
              if (data.status === "cancelled") receivedDone = true;
            },
            onDone(data) {
              receivedDone = true;
              patchConversationContext(data);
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
                  localOnly: false,
                  progress: undefined,
                  blocks,
                  content: extractCopyText(blocks, m.content),
                };
              });
            },
          },
          ctrl.signal,
        );

        if (ctrl.signal.aborted) return true;
        if (!receivedDone) throw new Error(streamError);
        await loadMessages(convId);
        await loadConversations(false);
        setWorkspaceVersion((v) => v + 1);
        return true;
      } catch (err) {
        if (ctrl.signal.aborted) return true;

        const errMsg =
          err instanceof ApiError
            ? err.status === 503
              ? "服务端尚未配置模型凭据（503），请先在 server/config.yaml 中配置 models.text.api_key"
              : err.status === 409
                ? err.message || "当前会话正在生成回答，请等待本轮完成后再发送"
                : err.message
            : err instanceof Error
              ? err.message
              : options.fallbackError;

        if (options.restoreOnPreOpenError) {
          const snapshot = options.restoreOnPreOpenError;
          updateAssistant(() => snapshot);
        } else {
          updateAssistant((m) => ({
            ...m,
            status: "failed",
            progress: undefined,
            blocks: finalizeBlocks(m.blocks ?? [], Date.now(), { status: "failed" }),
            errorMessage: errMsg,
            retryable: true,
          }));
        }
        toast.error(errMsg);
        return false;
      } finally {
        updateAssistant((m) => ({ ...m, progress: undefined }));
        if (streamAbortRef.current === ctrl) {
          streamAbortRef.current = null;
          stopControlRef.current = null;
          setStreaming(false);
        }
      }
    },
    [loadConversations, loadMessages],
  );

  useEffect(() => {
    if (!activeId || loadingMessages || streamAbortRef.current) return;
    const ctrl = new AbortController();
    void api.latestRun(activeId, ctrl.signal).then((run) => {
      if (ctrl.signal.aborted || !run || streamAbortRef.current) return;
      if (!["queued", "running"].includes(run.status)) {
        void streamRun(run.id, { onExecution(data) {
          if (!ctrl.signal.aborted && activeIdRef.current === activeId) setExecutions((prev) => [...prev.filter((item) => item.id !== data.id), data]);
        } }, ctrl.signal).catch((err: unknown) => {
          if (!ctrl.signal.aborted) toast.error(err instanceof Error ? err.message : "读取执行记录失败");
        });
        return;
      }
      const clientId = nextClientId("resumed");
      setMessages((prev) => [...prev, {
        id: 0, clientId, role: "assistant", content: "", status: "streaming", blocks: [],
        created_at: run.created_at,
      }]);
      void runAssistantStream(activeId, clientId, (handlers, signal) => streamRun(run.id, handlers, signal), {
        fallbackError: "恢复任务失败",
      });
    }).catch((err: unknown) => {
      if (!ctrl.signal.aborted) toast.error(err instanceof Error ? err.message : "恢复任务失败");
    });
    return () => ctrl.abort();
  }, [activeId, loadingMessages, runAssistantStream]);

  const sendMessage = useCallback(
    async (content: string, pendingAttachments: AttachmentBrief[] = []): Promise<boolean> => {
      const trimmed = content.trim();
      if (!trimmed || streaming) return false;

      let convId = activeIdRef.current;
      if (!convId) {
        const created = await createConversation();
        if (!created) return false;
        convId = created.id;
      }

      const now = new Date().toISOString();
      const userClientId = nextClientId("user");
      const assistantClientId = nextClientId("assistant");
      const attachmentIds = pendingAttachments.map((a) => a.id);

      const optimisticUser: ChatMessageItem = {
        id: 0,
        clientId: userClientId,
        role: "user",
        content: trimmed,
        status: "completed",
        attachment_ids: attachmentIds.length > 0 ? attachmentIds : undefined,
        attachments: pendingAttachments.length > 0 ? pendingAttachments : undefined,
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

      setMessages((prev) => [...prev, optimisticUser, optimisticAssistant]);

      return runAssistantStream(
        convId,
        assistantClientId,
        (handlers, signal) =>
          streamNewRun(
            convId,
            {
              content: trimmed,
              attachment_ids: attachmentIds.length > 0 ? attachmentIds : undefined,
              enable_thinking: enableThinkingRef.current,
            },
            handlers,
            signal,
          ),
        {
          onOpen() {
            setMessages((prev) =>
              prev.map((m) =>
                m.clientId === userClientId || m.clientId === assistantClientId
                  ? { ...m, localOnly: false }
                  : m,
              ),
            );
          },
          fallbackError: "发送消息失败",
        },
      );
    },
    [createConversation, runAssistantStream, streaming],
  );

  const retryMessage = useCallback(
    async (assistantClientId: string) => {
      if (streaming) return;
      const convId = activeIdRef.current;
      if (!convId) return;

      const current = messagesRef.current;
      const idx = current.findIndex((m) => m.clientId === assistantClientId);
      if (idx < 0 || idx !== current.length - 1) return;

      const targetMsg = current[idx];
      const prevUser = current.slice(0, idx).findLast((m) => m.role === "user");
      if (!prevUser) return;

      if (targetMsg.localOnly && targetMsg.id === 0) {
        const removeIds = new Set<string>([targetMsg.clientId]);
        if (prevUser.localOnly && prevUser.id === 0) removeIds.add(prevUser.clientId);
        setMessages((prev) => prev.filter((m) => !removeIds.has(m.clientId)));
        await sendMessage(prevUser.content, prevUser.attachments ?? []);
        return;
      }

      const snapshot: ChatMessageItem = targetMsg;
      setMessages((prev) =>
        prev.map((m) =>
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
      );

      await runAssistantStream(
        convId,
        assistantClientId,
        (handlers, signal) =>
          streamNewRun(
            convId,
            { enable_thinking: enableThinkingRef.current },
            handlers,
            signal,
          ),
        {
          restoreOnPreOpenError: snapshot,
          fallbackError: "重新生成失败",
        },
      );
    },
    [runAssistantStream, sendMessage, streaming],
  );

  const activeConversation = conversations.find((c) => c.id === activeId) ?? null;

  return {
    conversations,
    loadingConversations,
    activeId,
    activeConversation,
    messages,
    loadingMessages,
    streaming,
    executions,
    workspaceVersion,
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
