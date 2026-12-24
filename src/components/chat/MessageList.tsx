// MessageList.tsx 渲染 Claude 风格会话消息流、Agent 实时工作状态与基于 use-stick-to-bottom 的自动滚底。
import { memo, useState } from "react";
import { ArrowDown, Compass, Cpu, Loader2, Play, RotateCcw, Sparkles } from "lucide-react";
import { toast } from "sonner";
import { useStickToBottom } from "use-stick-to-bottom";

import { BrandMark } from "@/components/BrandMark";
import { CopyButton } from "@/components/chat/CopyButton";
import { MarkdownContent } from "@/components/chat/MarkdownContent";
import { MessageErrorCard } from "@/components/chat/MessageErrorCard";
import { TaskPlanCard } from "@/components/chat/TaskPlanCard";
import { ThinkingBlock } from "@/components/chat/ThinkingBlock";
import { ToolExecutionLedger } from "@/components/chat/ToolExecutionLedger";
import { FileCard } from "@/components/files/FileCard";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { useNowTicker } from "@/hooks/useNowTicker";
import { formatUserError } from "@/lib/errors";
import { downloadAuthenticatedFile, previewModeOf } from "@/lib/files";
import { formatElapsed, resolveLiveElapsedMs } from "@/lib/format";
import {
  extractCopyText,
  extractLatestTodos,
  formatAgentLabel,
  groupUserContentBlocks,
  isIncompleteStatus,
} from "@/lib/messageTimeline";
import { cn } from "@/lib/utils";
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

/** 展示模型阶段或并行子代理的实时工作状态条。 */
function AgentLiveStatus({ calls }: { calls: ProgressEventData[] }) {
  const hasLiveStart = calls.some((c) => c.state === "running" && c.startedAt !== undefined);
  const now = useNowTicker(hasLiveStart && calls.length > 0, 250);

  return (
    <div className="space-y-1.5">
      {calls.map((call) => {
        const isRunning = call.state === "running";
        const liveMs = resolveLiveElapsedMs(
          isRunning,
          now,
          call.startedAt,
          call.elapsed_ms,
        );
        const isSubAgent = call.agent !== "tutor";
        const RoleIcon =
          call.agent === "explorer" ? Compass : call.agent === "worker" ? Cpu : Sparkles;
        const phaseLabel = call.name === "model" ? "等待模型响应" : call.name;

        return (
          <div
            key={`${call.agent}:${call.parent_call_id ?? ""}:${call.call_id}`}
            role="status"
            className="flex items-center gap-2.5 rounded-xl bg-accent-soft/45 px-3 py-2 text-xs text-foreground"
          >
            <span className="flex size-5 shrink-0 items-center justify-center rounded-md bg-accent-soft text-accent">
              <Loader2
                className="size-3 animate-spin motion-reduce:[animation-duration:6s]"
                aria-hidden="true"
              />
            </span>
            {isSubAgent && (
              <Badge
                variant={call.agent === "worker" ? "success" : "accent"}
                className="px-1.5 py-px text-[10.5px]"
              >
                <RoleIcon className="size-2.5" aria-hidden="true" />
                <span>{formatAgentLabel(call.agent)}</span>
              </Badge>
            )}
            <span className="min-w-0 flex-1 truncate font-medium text-foreground/90">
              {phaseLabel}
            </span>
            {isRunning && (
              <span className="shrink-0 font-mono text-[11px] tabular-nums text-muted-foreground">
                已用时 {formatElapsed(liveMs)}
              </span>
            )}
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
      toast.error(formatUserError(err, "下载附件失败"));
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

function deriveAgentPhaseLabel(
  hasActiveThinking: boolean,
  hasRunningTool: boolean,
  hasProgress: boolean,
): string {
  if (hasRunningTool) return "执行工具";
  if (hasActiveThinking) return "深度思考";
  if (hasProgress) return "等待模型";
  return "生成中";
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
        className={cn("group flex flex-col items-end gap-2", rowClass)}
      >
        {segments.map((segment, segIdx) =>
          segment.kind === "text" ? (
            <div
              key={`${msg.clientId}-text-${segIdx}`}
              data-block-type="text"
              className="max-w-[84%] rounded-2xl bg-secondary px-4 py-2.5 text-[15px] leading-[1.68] whitespace-pre-wrap break-words text-foreground"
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
  const hasRunningTool = blocks.some(
    (b) => b.type === "tools" && b.steps.some((s) => s.status === "running"),
  );
  const progress = isStreamingMsg ? Object.values(msg.progress ?? {}) : [];
  const showPendingSpinner =
    isStreamingMsg &&
    progress.length === 0 &&
    !hasActiveThinking &&
    !hasRunningTool &&
    lastBlock?.type !== "text";
  const copyText = extractCopyText(blocks, msg.content);
  const canRetry = isLastMessage && hasPrevUser && !globalStreaming;
  const isIncomplete = isIncompleteStatus(msg.status);
  const showErrorActions = canRetry && Boolean(msg.errorMessage) && isIncomplete;
  const showFooterResume = canRetry && !showErrorActions && isIncomplete;
  const showFooterRegenerate =
    canRetry && !showErrorActions && (Boolean(copyText) || isIncomplete);
  const livePhase = isStreamingMsg
    ? deriveAgentPhaseLabel(hasActiveThinking, hasRunningTool, progress.length > 0)
    : null;
  const latestTodos = extractLatestTodos(blocks);

  return (
    <article className={cn("group flex items-start gap-3", rowClass)}>
      <div className="mt-0.5 flex size-7 shrink-0 items-center justify-center rounded-xl bg-accent-soft/85 text-primary">
        <BrandMark className="size-4" />
      </div>

      <div className="min-w-0 flex-1 space-y-2">
        <div className="flex items-center gap-2">
          <span translate="no" className="font-serif text-[13.5px] font-medium text-foreground/90">
            Mentorly
          </span>
          {livePhase && (
            <Badge variant="accent" className="gap-1.5 rounded-full px-2 py-px text-[11px]">
              <span className="size-1.5 animate-pulse rounded-full bg-primary" aria-hidden="true" />
              <span>{livePhase}</span>
            </Badge>
          )}
          {msg.status === "cancelled" && (
            <Badge variant="secondary" className="px-1.5 py-px text-[10.5px] text-muted-foreground">
              已停止
            </Badge>
          )}
        </div>

        {latestTodos && (
          <TaskPlanCard
            todos={latestTodos}
            streaming={isStreamingMsg}
          />
        )}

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

        {progress.length > 0 && <AgentLiveStatus calls={progress} />}

        {showPendingSpinner && (
          <div
            role="status"
            className="inline-flex items-center gap-2 py-1 text-[13px] text-muted-foreground"
          >
            <Loader2 className="size-3.5 animate-spin text-primary" aria-hidden="true" />
            <span>正在生成回答…</span>
          </div>
        )}

        {msg.errorMessage && (
          <MessageErrorCard
            message={msg.errorMessage}
            errorCode={msg.errorCode}
            runId={msg.run_id}
            showActions={showErrorActions}
            onContinue={() => onRetry(msg.clientId, "resume")}
            onRegenerate={() => onRetry(msg.clientId, "regenerate")}
          />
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
              <Button
                type="button"
                size="xs"
                variant="secondary"
                onClick={() => onRetry(msg.clientId, "resume")}
                className="bg-accent-soft text-accent hover:bg-primary/15"
              >
                <Play className="size-3" aria-hidden="true" />
                <span>继续执行</span>
              </Button>
            )}
            {showFooterRegenerate && (
              <Button
                type="button"
                size="xs"
                variant="ghost"
                onClick={() => onRetry(msg.clientId, "regenerate")}
                className="text-muted-foreground hover:text-foreground"
              >
                <RotateCcw className="size-3" aria-hidden="true" />
                <span>重新生成</span>
              </Button>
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
  const { scrollRef, contentRef, isAtBottom, scrollToBottom } = useStickToBottom({
    initial: "instant",
    resize: "instant",
  });

  if (loading) {
    return (
      <div className="min-h-0 flex-1 overflow-y-auto">
        <div className="mx-auto w-full max-w-[740px] space-y-7 px-4 py-8 sm:px-6">
          <Skeleton className="ml-auto h-11 w-3/5 rounded-2xl" />
          <div className="flex items-start gap-3">
            <Skeleton className="size-7 shrink-0 rounded-xl" />
            <div className="flex-1 space-y-2.5 pt-1">
              <Skeleton className="h-3.5 w-24" />
              <Skeleton className="h-4 w-5/6" />
              <Skeleton className="h-4 w-full" />
              <Skeleton className="h-4 w-2/3" />
            </div>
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
        ref={scrollRef}
        className="h-full overflow-y-auto overscroll-contain px-4 pt-6 pb-10 sm:px-6 thin-scrollbar [scrollbar-gutter:stable]"
      >
        <div ref={contentRef} className="mx-auto w-full max-w-[740px] space-y-8">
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

      {!isAtBottom && (
        <Button
          type="button"
          size={streaming ? "sm" : "icon-sm"}
          variant="ghost"
          onClick={() => void scrollToBottom()}
          aria-label="滚动到底部"
          title="回到底部"
          className={cn(
            "absolute right-5 bottom-3 z-20 rounded-full bg-card/95 text-foreground shadow-floating ring-1 ring-foreground/[0.08] backdrop-blur-md hover:bg-card dark:ring-white/[0.1]",
            streaming ? "h-8 gap-1.5 px-3 text-xs" : "size-8",
          )}
        >
          <ArrowDown className="size-3.5 text-primary" aria-hidden="true" />
          {streaming && <span>有新内容</span>}
        </Button>
      )}
    </div>
  );
}
