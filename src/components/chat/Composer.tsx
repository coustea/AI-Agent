import {
  memo,
  useEffect,
  useRef,
  useState,
  type ClipboardEvent,
  type DragEvent,
  type FormEvent,
  type KeyboardEvent,
} from "react";
import {
  ArrowUp,
  Brain,
  ChevronDown,
  ChevronUp,
  CopyPlus,
  Loader2,
  Paperclip,
  Square,
  Upload,
} from "lucide-react";
import { toast } from "sonner";

import { FileCard } from "@/components/files/FileCard";
import { api } from "@/lib/api";
import {
  ALLOWED_ATTACHMENT_EXTS,
  MAX_ATTACHMENTS_PER_MESSAGE,
  validateAttachmentFile,
} from "@/lib/files";
import {
  draftTextLength,
  draftUniqueAttachmentIds,
  hasDraftContent,
  moveDraftBlock,
  removeDraftBlock,
  updateDraftTextBlock,
  type DraftCursorTarget,
} from "@/lib/draftBlocks";
import { cn } from "@/lib/utils";
import type { Attachment, ComposerDraftBlock } from "@/types/api";

const MAX_TEXT_CHARS = 20000;

interface ComposerProps {
  conversationId: string | null;
  blocks: ComposerDraftBlock[];
  onChangeBlocks: (
    next: ComposerDraftBlock[] | ((prev: ComposerDraftBlock[]) => ComposerDraftBlock[]),
  ) => void;
  onInsertAttachment: (
    conversationId: string,
    attachment: Attachment,
    target?: DraftCursorTarget | null,
  ) => string;
  streaming: boolean;
  compacting: boolean;
  centered?: boolean;
  enableThinking: boolean;
  onToggleThinking: () => void;
  ensureConversationId: () => Promise<string | null>;
  onSend: (blocks: ComposerDraftBlock[]) => Promise<boolean>;
  onStop: () => void;
}

export const Composer = memo(function Composer({
  conversationId,
  blocks,
  onChangeBlocks,
  onInsertAttachment,
  streaming,
  compacting,
  centered = false,
  enableThinking,
  onToggleThinking,
  ensureConversationId,
  onSend,
  onStop,
}: ComposerProps) {
  const [uploadingByConv, setUploadingByConv] = useState<Record<string, number>>({});
  const [creatingForUpload, setCreatingForUpload] = useState(0);
  const [dragging, setDragging] = useState(false);

  const uploadingCount =
    (conversationId ? (uploadingByConv[conversationId] ?? 0) : 0) + creatingForUpload;
  const totalChars = draftTextLength(blocks);
  const uniqueAttachmentIds = draftUniqueAttachmentIds(blocks);
  const hasAttachments = blocks.some((b) => b.type !== "text");

  const formRef = useRef<HTMLFormElement>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const blocksRef = useRef<ComposerDraftBlock[]>(blocks);
  const prevConvIdRef = useRef<string | null>(conversationId);
  const activeCursorRef = useRef<DraftCursorTarget | null>(null);
  const pendingFocusIdRef = useRef<string | null>(null);
  const textareaRefs = useRef<Map<string, HTMLTextAreaElement>>(new Map());

  blocksRef.current = blocks;

  useEffect(() => {
    const prev = prevConvIdRef.current;
    prevConvIdRef.current = conversationId;
    // 切换不同已有会话时清空旧光标引用；从草稿态首次创建会话（null -> convId）保留原草稿与光标。
    if (prev !== null && prev !== conversationId) {
      activeCursorRef.current = null;
      pendingFocusIdRef.current = null;
    }
  }, [conversationId]);

  useEffect(() => {
    const maxHeight = hasAttachments ? 160 : centered ? 220 : 200;
    const textEls: HTMLTextAreaElement[] = [];
    for (const block of blocks) {
      if (block.type !== "text") continue;
      const el = textareaRefs.current.get(block.id);
      if (el) textEls.push(el);
    }
    // 分阶段批处理：先统一重置高度、再统一读取 scrollHeight、最后统一回写，消除循环内交替读写引发的重排抖动。
    for (const el of textEls) el.style.height = "auto";
    const heights = textEls.map((el) => Math.min(el.scrollHeight, maxHeight));
    textEls.forEach((el, i) => {
      el.style.height = `${heights[i]}px`;
    });

    const focusId = pendingFocusIdRef.current;
    if (focusId) {
      const target = textareaRefs.current.get(focusId);
      if (target) {
        pendingFocusIdRef.current = null;
        target.focus();
        activeCursorRef.current = {
          blockId: focusId,
          selectionStart: target.selectionStart ?? 0,
          selectionEnd: target.selectionEnd ?? 0,
        };
      }
    }
  }, [blocks, centered, hasAttachments]);

  const rememberCursor = (blockId: string, el: HTMLTextAreaElement) => {
    activeCursorRef.current = {
      blockId,
      selectionStart: el.selectionStart ?? el.value.length,
      selectionEnd: el.selectionEnd ?? el.value.length,
    };
  };

  const handleTextChange = (blockId: string, nextValue: string) => {
    const otherChars = blocksRef.current.reduce(
      (sum, b) => (b.type === "text" && b.id !== blockId ? sum + b.text.length : sum),
      0,
    );
    const allowed = Math.max(0, MAX_TEXT_CHARS - otherChars);
    const clamped = nextValue.length > allowed ? nextValue.slice(0, allowed) : nextValue;
    onChangeBlocks((prev) => updateDraftTextBlock(prev, blockId, clamped));
  };

  const uploadFiles = async (fileList: FileList | File[]) => {
    const incoming = Array.from(fileList);
    if (incoming.length === 0) return;

    const validFiles: File[] = [];
    for (const f of incoming) {
      const err = validateAttachmentFile(f);
      if (err) {
        toast.error(`${f.name}：${err}`);
      } else {
        validFiles.push(f);
      }
    }
    if (validFiles.length === 0) return;

    setCreatingForUpload((n) => n + 1);
    let convId: string | null = null;
    try {
      convId = await ensureConversationId();
    } finally {
      setCreatingForUpload((n) => Math.max(0, n - 1));
    }
    if (!convId) return;

    let currentTarget = prevConvIdRef.current === convId ? activeCursorRef.current : null;
    const knownUniqueIds = new Set(
      prevConvIdRef.current === convId ? draftUniqueAttachmentIds(blocksRef.current) : [],
    );

    for (const file of validFiles) {
      setUploadingByConv((prev) => ({ ...prev, [convId]: (prev[convId] ?? 0) + 1 }));
      try {
        const uploaded = await api.uploadAttachment(convId, file);
        const latestIds =
          prevConvIdRef.current === convId
            ? new Set([...knownUniqueIds, ...draftUniqueAttachmentIds(blocksRef.current)])
            : knownUniqueIds;
        if (!latestIds.has(uploaded.id) && latestIds.size >= MAX_ATTACHMENTS_PER_MESSAGE) {
          toast.warning(`单条消息最多附带 ${MAX_ATTACHMENTS_PER_MESSAGE} 个不同附件`);
          continue;
        }
        knownUniqueIds.add(uploaded.id);
        const nextFocusId = onInsertAttachment(convId, uploaded, currentTarget);
        if (nextFocusId) {
          currentTarget = { blockId: nextFocusId, selectionStart: 0, selectionEnd: 0 };
          if (prevConvIdRef.current === convId) {
            pendingFocusIdRef.current = nextFocusId;
            activeCursorRef.current = currentTarget;
          }
        }
        if (uploaded.extract_error) {
          toast.warning(`《${uploaded.filename}》文本提取失败：${uploaded.extract_error}`);
        }
      } catch (err) {
        toast.error(`${file.name} 上传失败：${err instanceof Error ? err.message : "未知错误"}`);
      } finally {
        setUploadingByConv((prev) => {
          const next = Math.max(0, (prev[convId] ?? 1) - 1);
          if (next === 0) {
            const copy = { ...prev };
            delete copy[convId];
            return copy;
          }
          return { ...prev, [convId]: next };
        });
      }
    }
  };

  const handleDuplicateAttachment = async (attachment: Attachment) => {
    const convId = conversationId ?? (await ensureConversationId());
    if (!convId) return;
    const nextFocusId = onInsertAttachment(
      convId,
      attachment,
      prevConvIdRef.current === convId ? activeCursorRef.current : null,
    );
    if (nextFocusId && prevConvIdRef.current === convId) {
      pendingFocusIdRef.current = nextFocusId;
      activeCursorRef.current = { blockId: nextFocusId, selectionStart: 0, selectionEnd: 0 };
    }
  };

  const triggerSend = async () => {
    if (!hasDraftContent(blocksRef.current) || streaming || uploadingCount > 0) return;
    activeCursorRef.current = null;
    await onSend(blocksRef.current);
  };

  const handleSubmit = (e: FormEvent) => {
    e.preventDefault();
    void triggerSend();
  };

  const handleKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === "Enter" && !e.shiftKey) {
      // IME 组合输入期间绝不拦截 Enter，避免中文选词误发。
      if (e.nativeEvent.isComposing || e.keyCode === 229) return;
      e.preventDefault();
      if (typeof formRef.current?.requestSubmit === "function") {
        formRef.current.requestSubmit();
      } else {
        void triggerSend();
      }
    }
  };

  const handleDragLeave = (e: DragEvent<HTMLFormElement>) => {
    if (!e.currentTarget.contains(e.relatedTarget as Node | null)) {
      setDragging(false);
    }
  };

  const handleDrop = (e: DragEvent<HTMLFormElement>) => {
    e.preventDefault();
    setDragging(false);
    if (e.dataTransfer.files?.length) {
      void uploadFiles(e.dataTransfer.files);
    }
  };

  const handlePaste = (blockId: string, e: ClipboardEvent<HTMLTextAreaElement>) => {
    rememberCursor(blockId, e.currentTarget);
    const files: File[] = [];
    for (const item of Array.from(e.clipboardData.items || [])) {
      if (item.kind === "file") {
        const f = item.getAsFile();
        if (f) files.push(f);
      }
    }
    if (files.length > 0) {
      e.preventDefault();
      void uploadFiles(files);
    }
  };

  const canSend = hasDraftContent(blocks) && uploadingCount === 0;
  let attachmentSeq = 0;

  return (
    <div
      className={cn(
        centered ? "w-full" : "shrink-0 bg-background px-4 pt-2 pb-4 sm:px-6",
      )}
    >
      <form
        ref={formRef}
        onSubmit={handleSubmit}
        onDragOver={(e) => {
          e.preventDefault();
          setDragging(true);
        }}
        onDragLeave={handleDragLeave}
        onDrop={handleDrop}
        className={cn(
          "composer-surface relative mx-auto w-full max-w-[768px] overflow-hidden rounded-[24px] border bg-elevated transition-colors",
          dragging
            ? "border-dashed border-accent bg-accent-soft/45"
            : "border-border/90 focus-within:border-foreground/30 focus-within:ring-2 focus-within:ring-ring/15",
        )}
      >
        {dragging && (
          <div className="pointer-events-none absolute inset-0 z-10 flex items-center justify-center gap-2 bg-elevated/88 text-xs font-medium text-accent backdrop-blur-[2px]">
            <Upload className="size-4 shrink-0" aria-hidden="true" />
            <span>释放文件以上传到当前对话（支持文档、代码与图片，单文件 ≤ 10 MB）</span>
          </div>
        )}

        <div
          data-testid="composer-blocks"
          className={cn(
            "px-4 pt-3.5 pb-1",
            hasAttachments && "max-h-[320px] space-y-2.5 overflow-y-auto thin-scrollbar",
          )}
        >
          {blocks.map((block, idx) => {
            if (block.type === "text") {
              const inputId = idx === 0 ? "chat-composer" : `chat-composer-${block.id}`;
              const isOnlyBlock = blocks.length === 1;
              const isLastBlock = idx === blocks.length - 1;
              const placeholder = isOnlyBlock
                ? "向 Mentorly 提问、粘贴截图或代码，或拖拽学习文档到这里…"
                : isLastBlock
                  ? "继续输入后续文字，或再次添加附件（按当前顺序发送）…"
                  : "输入说明文字…";
              return (
                <div key={block.id} data-block-type="text" data-block-index={idx}>
                  <label htmlFor={inputId} className="sr-only">
                    {idx === 0 ? "输入学习问题或创作任务" : `第 ${idx + 1} 段消息文字`}
                  </label>
                  <textarea
                    ref={(el) => {
                      if (el) textareaRefs.current.set(block.id, el);
                      else textareaRefs.current.delete(block.id);
                    }}
                    id={inputId}
                    name={idx === 0 ? "content" : `content-${idx}`}
                    rows={isOnlyBlock ? (centered ? 3 : 2) : 1}
                    enterKeyHint="send"
                    value={block.text}
                    onFocus={(e) => rememberCursor(block.id, e.currentTarget)}
                    onClick={(e) => rememberCursor(block.id, e.currentTarget)}
                    onKeyUp={(e) => rememberCursor(block.id, e.currentTarget)}
                    onSelect={(e) => rememberCursor(block.id, e.currentTarget)}
                    onChange={(e) => {
                      rememberCursor(block.id, e.currentTarget);
                      handleTextChange(block.id, e.target.value);
                    }}
                    onKeyDown={handleKeyDown}
                    onPaste={(e) => handlePaste(block.id, e)}
                    placeholder={placeholder}
                    className="block max-h-[220px] w-full resize-none bg-transparent text-[14.5px] leading-relaxed text-foreground placeholder:text-muted-foreground focus:outline-none"
                  />
                </div>
              );
            }

            attachmentSeq += 1;
            const currentOrder = attachmentSeq;
            const canMoveUp = idx > 0;
            const nextBlock = blocks[idx + 1];
            const canMoveDown =
              idx < blocks.length - 1 &&
              !(
                idx === blocks.length - 2 &&
                nextBlock?.type === "text" &&
                nextBlock.text.length === 0
              );

            return (
              <div
                key={block.id}
                data-block-type={block.type}
                data-block-index={idx}
                data-attachment-id={block.attachment.id}
                className="flex flex-wrap items-center gap-2"
              >
                <span className="inline-flex h-6 min-w-6 shrink-0 items-center justify-center rounded-full bg-muted px-1.5 font-mono text-[11px] font-medium tabular-nums text-muted-foreground">
                  #{currentOrder}
                </span>
                <FileCard
                  filename={block.attachment.filename}
                  size={block.attachment.size}
                  variant="composer"
                  extractError={block.attachment.extract_error}
                  onRemove={() => onChangeBlocks((prev) => removeDraftBlock(prev, block.id))}
                />
                <div className="flex items-center gap-0.5">
                  <button
                    type="button"
                    disabled={!canMoveUp}
                    aria-label={`上移附件 ${block.attachment.filename}`}
                    title="上移"
                    onClick={() => onChangeBlocks((prev) => moveDraftBlock(prev, block.id, -1))}
                    className="inline-flex size-7 items-center justify-center rounded-full text-muted-foreground transition-colors hover:bg-muted hover:text-foreground disabled:pointer-events-none disabled:opacity-30"
                  >
                    <ChevronUp className="size-3.5" aria-hidden="true" />
                  </button>
                  <button
                    type="button"
                    disabled={!canMoveDown}
                    aria-label={`下移附件 ${block.attachment.filename}`}
                    title="下移"
                    onClick={() => onChangeBlocks((prev) => moveDraftBlock(prev, block.id, 1))}
                    className="inline-flex size-7 items-center justify-center rounded-full text-muted-foreground transition-colors hover:bg-muted hover:text-foreground disabled:pointer-events-none disabled:opacity-30"
                  >
                    <ChevronDown className="size-3.5" aria-hidden="true" />
                  </button>
                  <button
                    type="button"
                    aria-label={`再次引用附件 ${block.attachment.filename}`}
                    title="在当前位置再次引用"
                    onClick={() => void handleDuplicateAttachment(block.attachment)}
                    className="inline-flex size-7 items-center justify-center rounded-full text-muted-foreground transition-colors hover:bg-muted hover:text-foreground"
                  >
                    <CopyPlus className="size-3.5" aria-hidden="true" />
                  </button>
                </div>
              </div>
            );
          })}
        </div>

        <div className="flex items-center justify-between gap-2 px-3 pt-1.5 pb-2.5">
          <div className="flex items-center gap-1.5">
            <input
              ref={fileInputRef}
              type="file"
              multiple
              accept={ALLOWED_ATTACHMENT_EXTS.join(",")}
              className="sr-only"
              onChange={(e) => {
                if (e.target.files?.length) {
                  void uploadFiles(e.target.files);
                }
                e.target.value = "";
              }}
            />

            <button
              type="button"
              disabled={uploadingCount > 0}
              onClick={() => fileInputRef.current?.click()}
              className="inline-flex h-8 items-center gap-1.5 rounded-full px-3 text-xs text-muted-foreground transition-colors hover:bg-muted hover:text-foreground disabled:pointer-events-none disabled:opacity-45"
            >
              {uploadingCount > 0 ? (
                <Loader2 className="size-3.5 animate-spin" aria-hidden="true" />
              ) : (
                <Paperclip className="size-3.5" aria-hidden="true" />
              )}
              <span>
                {uploadingCount > 0
                  ? `上传中 (${uploadingCount})…`
                  : uniqueAttachmentIds.size > 0
                    ? `附件 ${uniqueAttachmentIds.size}/${MAX_ATTACHMENTS_PER_MESSAGE}`
                    : "添加附件"}
              </span>
            </button>

            <button
              type="button"
              aria-pressed={enableThinking}
              title={enableThinking ? "已开启深度思考（点击关闭）" : "点击开启深度思考"}
              onClick={onToggleThinking}
              className={cn(
                "inline-flex h-8 items-center gap-1.5 rounded-full border px-3 text-xs transition-colors",
                enableThinking
                  ? "border-accent/25 bg-accent-soft font-medium text-accent"
                  : "border-transparent text-muted-foreground hover:bg-muted hover:text-foreground",
              )}
            >
              <Brain className="size-3.5" aria-hidden="true" />
              <span>深度思考</span>
            </button>
          </div>

          <div className="flex items-center gap-2.5">
            {compacting ? (
              <span className="text-[11px] text-muted-foreground">正在压缩上下文，可继续编辑草稿</span>
            ) : totalChars > 200 ? (
              <span className="font-mono text-[11px] tabular-nums text-muted-foreground">
                {totalChars} / {MAX_TEXT_CHARS}
              </span>
            ) : (
              <span className="hidden text-[11px] text-muted-foreground sm:inline">
                Enter 发送 · Shift+Enter 换行
              </span>
            )}

            {streaming ? (
              <button
                type="button"
                onClick={onStop}
                aria-label="停止生成"
                className="interactive-press inline-flex h-8 items-center gap-1.5 rounded-full bg-foreground px-3 text-xs font-medium text-background hover:opacity-90"
              >
                <Square className="size-3 fill-current" aria-hidden="true" />
                <span>停止</span>
              </button>
            ) : (
              <button
                type="submit"
                disabled={!canSend}
                aria-label="发送消息"
                className="interactive-press inline-flex size-8 items-center justify-center rounded-full bg-primary text-primary-foreground hover:bg-primary/90 disabled:pointer-events-none disabled:opacity-30"
              >
                <ArrowUp className="size-4" aria-hidden="true" />
              </button>
            )}
          </div>
        </div>
      </form>
    </div>
  );
});
