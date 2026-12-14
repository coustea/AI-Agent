import { memo, useEffect, useRef, useState } from "react";
import { AlertCircle, ArrowDown, Loader2, RotateCcw } from "lucide-react";
import { toast } from "sonner";

import { BrandMark } from "@/components/BrandMark";
import { CopyButton } from "@/components/chat/CopyButton";
import { MarkdownContent } from "@/components/chat/MarkdownContent";
import { ThinkingBlock } from "@/components/chat/ThinkingBlock";
import { ToolExecutionLedger } from "@/components/chat/ToolExecutionLedger";
import { FileCard } from "@/components/files/FileCard";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import {
  downloadAuthenticatedFile,
  formatElapsed,
  formatInteger,
  previewModeOf,
} from "@/lib/files";
import { extractCopyText, extractUserCopyText, formatAgentLabel } from "@/lib/messageBlocks";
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
  onRetry: (assistantClientId: string) => void;
  onPreviewAttachment: (file: PreviewableFile) => void;
}

function StreamingStatusPill({ calls }: { calls: ProgressEventData[] }) {
  const [now, setNow] = useState<number | null>(null);
  const hasLiveStart = calls.some((c) => c.startedAt !== undefined);

  useEffect(() => {
    if (!hasLiveStart || calls.length === 0) {
      setNow(null);
      return;
    }
    setNow(Date.now());
    const id = window.setInterval(() => setNow(Date.now()), 250);
    return () => window.clearInterval(id);
  }, [hasLiveStart, calls.length]);

  return (
    <div className="space-y-1">
      {calls.map((call) => {
        const liveMs =
          now !== null && call.startedAt !== undefined
            ? Math.max(call.elapsed_ms, now - call.startedAt)
            : call.elapsed_ms;
        const agentLabel =
          call.agent !== "tutor" && call.name !== "summary"
            ? `${formatAgentLabel(call.agent)} · `
            : "";
        const phaseLabel =
          call.name === "summary" || call.phase === "summary"
            ? "正在整理上下文"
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
              {` · 已用时 ${formatElapsed(liveMs)}`}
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
  onRetry: (assistantClientId: string) => void;
  onPreviewAttachment: (file: PreviewableFile) => void;
}

const MessageRow = memo(function MessageRow({
  msg,
  isLastMessage,
  hasPrevUser,
  globalStreaming,
  onRetry,
  onPreviewAttachment,
}: MessageRowProps) {
  if (msg.role === "user") {
    const orderedBlocks: MessageContentBlock[] =
      msg.contentBlocks && msg.contentBlocks.length > 0
        ? msg.contentBlocks
        : [
            ...(msg.attachments ?? []).map(
              (att): MessageContentBlock => ({
                type: att.kind === "image" ? "image" : "file",
                attachment_id: att.id,
                attachment: att,
              }),
            ),
            ...(msg.content ? [{ type: "text" as const, text: msg.content }] : []),
          ];

    type AttachmentBlock = Extract<MessageContentBlock, { type: "image" | "file" }>;
    type Segment =
      | { kind: "text"; text: string; key: string }
      | { kind: "attachments"; items: Array<{ block: AttachmentBlock; key: string }>; key: string };

    // 按原始消息块顺序渲染，仅将紧邻的连续附件排在一行，绝不打乱图文交错顺序。
    const segments: Segment[] = [];
    orderedBlocks.forEach((block, idx) => {
      if (block.type === "text") {
        if (!block.text) return;
        segments.push({ kind: "text", text: block.text, key: `${msg.clientId}-text-${idx}` });
        return;
      }
      if (!block.attachment) return;
      const last = segments[segments.length - 1];
      const item = { block, key: `${msg.clientId}-att-${block.attachment_id}-${idx}` };
      if (last?.kind === "attachments") {
        last.items.push(item);
      } else {
        segments.push({ kind: "attachments", items: [item], key: `${msg.clientId}-atts-${idx}` });
      }
    });

    const userCopyText = extractUserCopyText(orderedBlocks, msg.content);

    return (
      <article data-role="user" className="group flex flex-col items-end gap-2">
        {segments.map((segment) =>
          segment.kind === "text" ? (
            <div
              key={segment.key}
              data-block-type="text"
              className="max-w-[80%] rounded-[20px] bg-secondary px-4.5 py-2.5 text-[15px] leading-[1.68] whitespace-pre-wrap break-words text-foreground"
            >
              {segment.text}
            </div>
          ) : (
            <div
              key={segment.key}
              className="flex max-w-[90%] flex-wrap justify-end gap-2"
            >
              {segment.items.map(({ block, key }) => (
                <div
                  key={key}
                  data-block-type={block.type}
                  data-attachment-id={block.attachment_id}
                >
                  <MessageAttachmentItem
                    item={block.attachment}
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
    lastBlock?.type !== "text";
  const copyText = extractCopyText(blocks, msg.content);
  const canRetry = isLastMessage && hasPrevUser && !globalStreaming;
  const showRetry = canRetry && msg.errorMessage && msg.retryable;
  const showRegenerate = canRetry && !showRetry && (copyText || msg.status === "cancelled");

  const usageTooltipParts = [
    "供应商已返回的累计消耗，包含主代理、子代理和摘要；缺失 usage 的调用未计入",
  ];
  if (msg.cachedTokens && msg.cachedTokens > 0) {
    usageTooltipParts.push(`含缓存命中 ${formatInteger(msg.cachedTokens)} tokens`);
  }
  if (msg.modelCalls && msg.modelCalls > 1) {
    usageTooltipParts.push(`共 ${msg.modelCalls} 次模型调用`);
  }

  return (
    <article className="group flex items-start gap-3.5">
      <BrandMark className="mt-0.5 size-[18px] shrink-0 text-accent" />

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
            {showRetry && (
              <Button
                type="button"
                size="sm"
                variant="outline"
                onClick={() => onRetry(msg.clientId)}
                className="h-7 gap-1 border-destructive/50 bg-background px-2.5 text-xs text-destructive hover:bg-destructive hover:text-destructive-foreground"
              >
                <RotateCcw className="size-3" aria-hidden="true" />
                <span>重试</span>
              </Button>
            )}
          </div>
        )}

        {!isStreamingMsg && (copyText || showRegenerate) && (
          <div
            className={
              isLastMessage
                ? "flex items-center gap-1 pt-0.5"
                : "hover-reveal flex items-center gap-1 pt-0.5"
            }
          >
            {copyText && <CopyButton text={copyText} label="复制回答" />}
            {showRegenerate && (
              <button
                type="button"
                onClick={() => onRetry(msg.clientId)}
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
  const [showScrollBtn, setShowScrollBtn] = useState(false);

  const handleScroll = () => {
    const el = scrollerRef.current;
    if (!el) return;
    const nearBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 80;
    stickToBottomRef.current = nearBottom;
    setShowScrollBtn(!nearBottom);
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
    setShowScrollBtn(false);
    el.scrollTo({ top: el.scrollHeight, behavior: "smooth" });
  };

  if (loading) {
    return (
      <div className="mx-auto w-full max-w-[768px] space-y-6 px-4 py-8 sm:px-6">
        <Skeleton className="ml-auto h-12 w-2/3 rounded-2xl" />
        <div className="space-y-2.5">
          <Skeleton className="h-4 w-5/6" />
          <Skeleton className="h-4 w-full" />
          <Skeleton className="h-4 w-3/4" />
        </div>
      </div>
    );
  }

  let seenUser = false;

  return (
    <div className="relative min-h-0 flex-1">
      <div
        ref={scrollerRef}
        onScroll={handleScroll}
        className="h-full overflow-y-auto overscroll-contain px-4 pt-6 pb-10 sm:px-6 thin-scrollbar [scrollbar-gutter:stable]"
      >
        <div ref={contentRef} className="mx-auto w-full max-w-[768px] space-y-9">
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
          className="absolute bottom-3 left-1/2 h-8 -translate-x-1/2 gap-1.5 rounded-full border-border bg-card px-3.5 text-xs shadow-md hover:bg-muted"
        >
          <ArrowDown className="size-3.5" aria-hidden="true" />
          <span>回到底部</span>
        </Button>
      )}
    </div>
  );
}
