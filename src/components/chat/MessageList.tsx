import { memo, useEffect, useRef, useState } from "react";
import { AlertCircle, ArrowDown, Loader2, Play, RotateCcw } from "lucide-react";
import { toast } from "sonner";

import { BrandMark } from "@/components/BrandMark";
import { CopyButton } from "@/components/chat/CopyButton";
import { CompactionCard } from "@/components/chat/CompactionCard";
import { MarkdownContent } from "@/components/chat/MarkdownContent";
import { ThinkingBlock } from "@/components/chat/ThinkingBlock";
import { ToolExecutionLedger } from "@/components/chat/ToolExecutionLedger";
import { FileCard } from "@/components/files/FileCard";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { useNowTicker } from "@/hooks/useNowTicker";
import {
  downloadAuthenticatedFile,
  previewModeOf,
} from "@/lib/files";
import { formatElapsed, formatInteger } from "@/lib/format";
import {
  extractCopyText,
  formatAgentLabel,
  groupUserContentBlocks,
  isIncompleteStatus,
} from "@/lib/messageTimeline";
import type {
  AttachmentBrief,
  ChatMessageItem,
  MessageBlock,
  MessageContentBlock,
  PreviewableFile,
  ProgressEventData,
} from "@/types/api";

interface MessageListProps {
  messages: ChatMessageItem[];
  loading: boolean;
  streaming: boolean;
  onRetry: (assistantClientId: string, mode?: "resume" | "regenerate") => void;
  onPreviewAttachment: (file: PreviewableFile) => void;
}

function StreamingStatusPill({ calls }: { calls: ProgressEventData[] }) {
  const hasLiveStart = calls.some((c) => c.state === "running" && c.startedAt !== undefined);
  const now = useNowTicker(hasLiveStart && calls.length > 0, 250);

  return (
    <div className="space-y-1">
      {calls.map((call) => {
        const isRunning = call.state === "running";
        const liveMs =
          isRunning && now !== null && call.startedAt !== undefined
            ? Math.max(call.elapsed_ms, now - call.startedAt)
            : call.elapsed_ms;
        const agentLabel =
          call.agent !== "tutor"
            ? `${formatAgentLabel(call.agent)} · `
            : "";
        const phaseLabel =
          call.detail?.trim()
            ? call.detail.trim()
            : call.phase === "prepare"
              ? call.name
              : "等待模型响应";
        const attemptLabel = call.attempt && call.attempt > 1 ? ` · 第 ${call.attempt} 次重试` : "";

        return (
          <div
            key={`${call.agent}:${call.parent_call_id ?? ""}:${call.call_id}`}
            role="status"
            className="inline-flex items-center gap-2 rounded-lg border border-border/70 bg-sidebar/90 px-2.5 py-1 text-xs text-muted-foreground"
          >
            <Loader2
              className="size-3.5 shrink-0 animate-spin text-accent motion-reduce:[animation-duration:6s]"
              aria-hidden="true"
            />
            <span>
              {agentLabel}
              {phaseLabel}
              {attemptLabel}
              {isRunning ? ` · 已用时 ${formatElapsed(liveMs)}` : ""}
            </span>
          </div>
        );
      })}
    </div>
  );
}

function MessageAttachmentItem({
  item,
  onPreview,
}: {
  item: AttachmentBrief;
  onPreview: (file: PreviewableFile) => void;
}) {
  const [busy, setBusy] = useState(false);
  const canPreview = previewModeOf(item.filename) !== "none";

  const handleDownload = async () => {
    setBusy(true);
    try {
      await downloadAuthenticatedFile(item.download_url, item.filename);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "下载附件失败");
    } finally {
      setBusy(false);
    }
  };

  const handlePrimary = () => {
    if (canPreview) {
      onPreview({
        name: item.filename,
        size: item.size,
        download_url: item.download_url,
      });
    } else {
      void handleDownload();
    }
  };

  return (
    <FileCard
      filename={item.filename}
      size={item.size}
      variant="message"
      busy={busy}
      onPrimaryAction={handlePrimary}
      onDownload={() => void handleDownload()}
    />
  );
}

interface MessageRowProps {
  msg: ChatMessageItem;
  isLastMessage: boolean;
  hasPrevUser: boolean;
  globalStreaming: boolean;
  deferred: boolean;
  onRetry: (assistantClientId: string, mode?: "resume" | "regenerate") => void;
  onPreviewAttachment: (file: PreviewableFile) => void;
}

const MessageRow = memo(function MessageRow({
  msg,
  isLastMessage,
  hasPrevUser,
  globalStreaming,
  deferred,
  onRetry,
  onPreviewAttachment,
}: MessageRowProps) {
  const rowClass = deferred ? "message-deferred" : undefined;

  if (msg.role === "user") {
    const orderedBlocks: MessageContentBlock[] =
      msg.contentBlocks && msg.contentBlocks.length > 0
        ? msg.contentBlocks
        : msg.content
          ? [{ type: "text", text: msg.content }]
          : [];

    const segments = groupUserContentBlocks(orderedBlocks);
    const userCopyText = extractCopyText(orderedBlocks, msg.content);

    return (
      <article
        data-role="user"
        className={rowClass ? `group flex flex-col items-end gap-2 ${rowClass}` : "group flex flex-col items-end gap-2"}
      >
        {segments.map((segment, segIdx) =>
          segment.kind === "text" ? (
            <div
              key={`${msg.clientId}-text-${segIdx}`}
              data-block-type="text"
              className="max-w-[82%] rounded-[20px] border border-border/60 bg-secondary/90 px-4.5 py-2.5 text-[15px] leading-[1.68] whitespace-pre-wrap break-words text-foreground shadow-2xs"
            >
              {segment.text}
            </div>
          ) : (
            <div
              key={`${msg.clientId}-atts-${segIdx}`}
              className="flex max-w-[90%] flex-wrap justify-end gap-2"
            >
              {segment.items.map((item, itemIdx) => (
                <div
                  key={`${msg.clientId}-att-${item.attachment.id}-${itemIdx}`}
                  data-block-type={item.type}
                  data-attachment-id={item.attachment.id}
                >
                  <MessageAttachmentItem
                    item={item.attachment}
                    onPreview={onPreviewAttachment}
                  />
                </div>
              ))}
            </div>
          ),
        )}
        {userCopyText && (
          <div className="hover-reveal">
            <CopyButton text={userCopyText} label="复制提问" />
          </div>
        )}
      </article>
    );
  }

  const isStreamingMsg = msg.status === "streaming";
  const blocks: MessageBlock[] =
    msg.blocks ?? (msg.content ? [{ type: "text", text: msg.content }] : []);
  const lastBlock = blocks[blocks.length - 1];
  const hasActiveThinking = lastBlock?.type === "thinking" && Boolean(lastBlock.streaming);
  const hasRunningTool =
    lastBlock?.type === "tools" && lastBlock.steps.some((s) => s.status === "running");
  const progress = isStreamingMsg ? Object.values(msg.progress ?? {}) : [];
  const showPendingSpinner =
    isStreamingMsg &&
    progress.length === 0 &&
    !hasActiveThinking &&
    !hasRunningTool &&
    lastBlock?.type !== "text" && lastBlock?.type !== "compaction";
  const copyText = extractCopyText(blocks, msg.content);
  const canRetry = isLastMessage && hasPrevUser && !globalStreaming;
  const isIncomplete = isIncompleteStatus(msg.status);
  const showErrorActions = canRetry && Boolean(msg.errorMessage) && isIncomplete;
  const showFooterResume = canRetry && !showErrorActions && isIncomplete;
  const showFooterRegenerate =
    canRetry && !showErrorActions && (Boolean(copyText) || isIncomplete);

  const usageTooltipParts = [
    "ModelGate 返回的本任务累计消耗，包含主代理、子代理、摘要和视觉调用",
  ];
  const source = msg.usage?.usage_source;
  if (source === "mixed") usageTooltipParts.push("累计用量包含供应商实测与网关估算");
  if (source === "estimated") usageTooltipParts.push("累计用量来自网关估算");
  if (source === "provider") usageTooltipParts.push("累计用量来自供应商实测");
  const cachedTokens = msg.usage?.cached_tokens ?? 0;
  const modelCalls = msg.usage?.model_calls ?? 0;
  if (cachedTokens > 0) {
    usageTooltipParts.push(`含缓存命中 ${formatInteger(cachedTokens)} tokens`);
  }
  if (modelCalls > 1) {
    usageTooltipParts.push(`共 ${modelCalls} 次模型调用`);
  }
  const pendingCalls = msg.usage?.pending_calls ?? 0;
  const unknownCalls = msg.usage?.unknown_calls ?? 0;
  if (pendingCalls > 0) usageTooltipParts.push(`进行中调用 ${pendingCalls} 次`);
  if (unknownCalls > 0) usageTooltipParts.push(`未取得用量调用 ${unknownCalls} 次`);

  return (
    <article
      className={rowClass ? `group flex items-start gap-3 ${rowClass}` : "group flex items-start gap-3"}
    >
      <div className="mt-0.5 flex size-6 shrink-0 items-center justify-center rounded-lg bg-accent-soft text-accent ring-1 ring-accent/15">
        <BrandMark className="size-3.5" />
      </div>

      <div className="min-w-0 flex-1 space-y-2">
        <div className="flex items-center justify-between gap-2">
          <span translate="no" className="text-xs font-medium text-muted-foreground">
            Mentorly
          </span>
          <div className="flex items-center gap-2 font-mono text-[11px] tabular-nums text-muted-foreground">
            {msg.usage?.total_tokens != null && (
              <span title={usageTooltipParts.join("；")}>
                {formatInteger(msg.usage.total_tokens)} tokens
                {msg.usage.complete === false ? "（部分已知）" : ""}
              </span>
            )}
            {msg.elapsedMs !== undefined && msg.elapsedMs > 0 && (
              <span>{formatElapsed(msg.elapsedMs)}</span>
            )}
            {msg.status === "cancelled" && (
              <span className="rounded-md bg-muted px-1.5 py-0.5 font-sans text-[10px]">
                已停止
              </span>
            )}
          </div>
        </div>

        {blocks.map((block, blockIdx) => {
          if (block.type === "compaction") {
            return <CompactionCard key={block.progress.call_id} progress={block.progress} />;
          }
          if (block.type === "thinking") {
            return (
              <ThinkingBlock
                key={`${msg.clientId}-think-${blockIdx}`}
                thinking={block.text}
                thinkingMs={block.elapsedMs}
                startedAt={block.startedAt}
                streaming={Boolean(block.streaming)}
              />
            );
          }
          if (block.type === "tools") {
            return (
              <ToolExecutionLedger
                key={`${msg.clientId}-tools-${block.steps[0]?.callId ?? blockIdx}`}
                steps={block.steps}
              />
            );
          }
          return (
            <MarkdownContent
              key={`${msg.clientId}-text-${blockIdx}`}
              content={block.text}
              streaming={isStreamingMsg && blockIdx === blocks.length - 1}
            />
          );
        })}

        {progress.length > 0 && <StreamingStatusPill calls={progress} />}

        {showPendingSpinner && (
          <div role="status" className="flex items-center gap-2 py-1.5 text-xs text-muted-foreground">
            <Loader2 className="size-3.5 animate-spin text-accent" aria-hidden="true" />
            <span>正在生成回答…</span>
          </div>
        )}

        {msg.errorMessage && (
          <div
            role="alert"
            className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-destructive/40 bg-destructive-subtle px-3.5 py-2.5 text-xs text-destructive"
          >
            <span className="flex min-w-0 flex-1 items-start gap-2">
              <AlertCircle className="mt-0.5 size-4 shrink-0" aria-hidden="true" />
              <span className="min-w-0 break-all whitespace-pre-wrap">{msg.errorMessage}</span>
            </span>
            {msg.run_id && (
              <span className="break-all text-muted-foreground">运行编号：{msg.run_id}</span>
            )}
            <CopyButton
              text={`${msg.errorMessage}${msg.run_id ? `\n运行编号：${msg.run_id}` : ""}`}
              label="复制错误信息"
            />
            {showErrorActions && (
              <div className="flex items-center gap-1.5">
                <Button
                  type="button"
                  size="sm"
                  variant="default"
                  onClick={() => onRetry(msg.clientId, "resume")}
                  className="h-7 gap-1 px-2.5 text-xs"
                >
                  <Play className="size-3" aria-hidden="true" />
                  <span>继续执行</span>
                </Button>
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  onClick={() => onRetry(msg.clientId, "regenerate")}
                  className="h-7 gap-1 border-destructive/40 bg-background px-2.5 text-xs text-destructive hover:bg-destructive hover:text-destructive-foreground"
                >
                  <RotateCcw className="size-3" aria-hidden="true" />
                  <span>重新生成</span>
                </Button>
              </div>
            )}
          </div>
        )}

        {!isStreamingMsg && (copyText || showFooterResume || showFooterRegenerate) && (
          <div
            className={
              isLastMessage
                ? "flex items-center gap-1 pt-0.5"
                : "hover-reveal flex items-center gap-1 pt-0.5"
            }
          >
            {copyText && <CopyButton text={copyText} label="复制回答" />}
            {showFooterResume && (
              <button
                type="button"
                onClick={() => onRetry(msg.clientId, "resume")}
                className="inline-flex h-7 items-center gap-1 rounded-md bg-accent/12 px-2.5 text-xs font-medium text-accent transition-colors hover:bg-accent/20"
              >
                <Play className="size-3" aria-hidden="true" />
                <span>继续执行</span>
              </button>
            )}
            {showFooterRegenerate && (
              <button
                type="button"
                onClick={() => onRetry(msg.clientId, "regenerate")}
                className="inline-flex h-7 items-center gap-1 rounded-md px-2 text-xs text-muted-foreground transition-colors hover:bg-muted hover:text-foreground"
              >
                <RotateCcw className="size-3" aria-hidden="true" />
                <span>重新生成</span>
              </button>
            )}
          </div>
        )}
      </div>
    </article>
  );
});

export function MessageList({
  messages,
  loading,
  streaming,
  onRetry,
  onPreviewAttachment,
}: MessageListProps) {
  const scrollerRef = useRef<HTMLDivElement>(null);
  const contentRef = useRef<HTMLDivElement>(null);
  const stickToBottomRef = useRef(true);
  const showScrollBtnRef = useRef(false);
  const [showScrollBtn, setShowScrollBtn] = useState(false);

  const handleScroll = () => {
    const el = scrollerRef.current;
    if (!el) return;
    const nearBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 80;
    stickToBottomRef.current = nearBottom;
    const shouldShow = !nearBottom;
    if (showScrollBtnRef.current !== shouldShow) {
      showScrollBtnRef.current = shouldShow;
      setShowScrollBtn(shouldShow);
    }
  };

  useEffect(() => {
    const el = scrollerRef.current;
    if (!el || !stickToBottomRef.current) return;
    el.scrollTop = el.scrollHeight;
  }, [messages, streaming]);

  useEffect(() => {
    if (!streaming) return;
    const contentEl = contentRef.current;
    if (!contentEl || typeof ResizeObserver === "undefined") return;
    let rafId: number | null = null;
    const observer = new ResizeObserver(() => {
      if (!stickToBottomRef.current || rafId !== null) return;
      rafId = window.requestAnimationFrame(() => {
        rafId = null;
        const scroller = scrollerRef.current;
        if (scroller && stickToBottomRef.current) {
          scroller.scrollTop = scroller.scrollHeight;
        }
      });
    });
    observer.observe(contentEl);
    return () => {
      observer.disconnect();
      if (rafId !== null) window.cancelAnimationFrame(rafId);
    };
  }, [loading, streaming]);

  const scrollToBottom = () => {
    const el = scrollerRef.current;
    if (!el) return;
    stickToBottomRef.current = true;
    showScrollBtnRef.current = false;
    setShowScrollBtn(false);
    el.scrollTo({ top: el.scrollHeight, behavior: "smooth" });
  };

  if (loading) {
    return (
      <div className="mx-auto w-full max-w-[768px] space-y-7 px-4 py-8 sm:px-6">
        <Skeleton className="ml-auto h-11 w-3/5 rounded-[20px]" />
        <div className="flex items-start gap-3">
          <Skeleton className="size-6 shrink-0 rounded-lg" />
          <div className="flex-1 space-y-2.5 pt-1">
            <Skeleton className="h-3.5 w-24" />
            <Skeleton className="h-4 w-5/6" />
            <Skeleton className="h-4 w-full" />
            <Skeleton className="h-4 w-2/3" />
          </div>
        </div>
      </div>
    );
  }

  let seenUser = false;
  const deferThreshold = messages.length > 10 ? messages.length - 6 : 0;

  return (
    <div className="relative min-h-0 flex-1">
      <div
        ref={scrollerRef}
        onScroll={handleScroll}
        className="h-full overflow-y-auto overscroll-contain px-4 pt-6 pb-10 sm:px-6 thin-scrollbar [scrollbar-gutter:stable]"
      >
        <div ref={contentRef} className="mx-auto w-full max-w-[768px] space-y-8">
          {messages.map((msg, idx) => {
            const hasPrevUser = seenUser;
            if (msg.role === "user") seenUser = true;
            return (
              <MessageRow
                key={msg.clientId}
                msg={msg}
                isLastMessage={idx === messages.length - 1}
                hasPrevUser={hasPrevUser}
                globalStreaming={streaming}
                deferred={idx < deferThreshold && msg.status !== "streaming"}
                onRetry={onRetry}
                onPreviewAttachment={onPreviewAttachment}
              />
            );
          })}
        </div>
      </div>

      {showScrollBtn && (
        <Button
          type="button"
          size="sm"
          variant="outline"
          onClick={scrollToBottom}
          aria-label="滚动到底部"
          className="absolute bottom-3 left-1/2 h-8 -translate-x-1/2 gap-1.5 rounded-full border-border bg-card/92 px-3.5 text-xs shadow-md backdrop-blur-sm hover:bg-muted"
        >
          <ArrowDown className="size-3.5 text-accent" aria-hidden="true" />
          <span>{streaming ? "有新内容 · 回到底部" : "回到底部"}</span>
        </Button>
      )}
    </div>
  );
}
