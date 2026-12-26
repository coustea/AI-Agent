// Composer.tsx 渲染 Claude 风格多模态输入框：集成附件、深度思考、画布模式开关与模型选择器。
import {
  memo,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ClipboardEvent,
  type FormEvent,
  type KeyboardEvent,
} from "react";
import {
  ArrowUp,
  Check,
  ChevronDown,
  ChevronUp,
  Columns2,
  CopyPlus,
  Loader2,
  Paperclip,
  RefreshCw,
  Shuffle,
  Square,
  Upload,
} from "lucide-react";
import { useDropzone } from "react-dropzone";
import TextareaAutosize from "react-textarea-autosize";
import { toast } from "sonner";

import { FileCard } from "@/components/files/FileCard";
import { ThinkingControl } from "@/components/chat/ThinkingControl";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuGroup,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Toggle } from "@/components/ui/toggle";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { ContextUsageBadge } from "@/components/chat/ContextUsageBadge";
import { useModelSelection } from "@/hooks/useModelSelection";
import { api } from "@/lib/api";
import { formatUserError } from "@/lib/errors";
import {
  ALLOWED_ATTACHMENT_EXTS,
  MAX_ATTACHMENTS_PER_MESSAGE,
  canAttachWithinLimit,
  validateAttachmentFile,
} from "@/lib/files";
import {
  canMoveDraftBlock,
  draftTextLength,
  draftUniqueAttachmentIds,
  hasDraftContent,
  moveDraftBlock,
  removeDraftBlock,
  updateDraftTextBlock,
  type DraftCursorTarget,
} from "@/lib/draftBlocks";
import { cn } from "@/lib/utils";
import { useWorkspaceStore } from "@/stores/workspaceStore";
import type {
  Attachment,
  ComposerDraftBlock,
  ContextUsageSnapshot,
  ModelOption,
  ReasoningEffort,
} from "@/types/api";

const MAX_TEXT_CHARS = 20000;

/** 提取精炼的模型展示名（去掉前缀 provider/），完整标识保留在下拉列表与提示中。 */
function formatShortModelName(id: string): string {
  const slashIdx = id.lastIndexOf("/");
  return slashIdx >= 0 && slashIdx < id.length - 1 ? id.slice(slashIdx + 1) : id;
}

/** 输入框右侧模型选择器：紧邻发送按钮，遵循 Claude 创作流并在窄分屏下保持单行紧凑。 */
function ComposerModelSelector({ disabled }: { disabled: boolean }) {
  const {
    models,
    currentModel,
    currentOption,
    loading,
    switching,
    error,
    reload,
    selectModel,
    switchRandomModel,
  } = useModelSelection();

  const modelName = currentOption?.id ?? currentModel;
  const modelProvider = currentOption?.owned_by ?? "";
  const busy = loading || switching;
  const shortLabel = modelName
    ? formatShortModelName(modelName)
    : loading
      ? "加载模型…"
      : "无可用模型";

  const modelGroups = useMemo(
    () =>
      Array.from(
        models.reduce((groups, model) => {
          const items = groups.get(model.owned_by) ?? [];
          items.push(model);
          groups.set(model.owned_by, items);
          return groups;
        }, new Map<string, ModelOption[]>()),
      ),
    [models],
  );

  if (error) {
    return (
      <Button
        type="button"
        variant="ghost"
        size="sm"
        onClick={() => void reload()}
        aria-label="重试加载模型目录"
        className="h-8 max-w-[140px] gap-1.5 rounded-xl px-2 text-xs text-muted-foreground hover:text-foreground"
      >
        <RefreshCw className="size-3 shrink-0" aria-hidden="true" />
        <span className="truncate">重试模型</span>
      </Button>
    );
  }

  return (
    <DropdownMenu>
      <Tooltip>
        <TooltipTrigger asChild>
          <DropdownMenuTrigger asChild>
            <Button
              type="button"
              variant="ghost"
              size="sm"
              disabled={disabled || busy || models.length === 0}
              aria-label="选择模型"
              className="h-8 max-w-[136px] gap-1 rounded-xl px-2.5 text-xs font-medium text-muted-foreground hover:bg-muted/80 hover:text-foreground @[520px]:max-w-[208px]"
            >
              {busy && <Loader2 className="size-3 shrink-0 animate-spin" aria-hidden="true" />}
              <span className="min-w-0 truncate text-foreground/85">{shortLabel}</span>
              <ChevronDown className="size-3.5 shrink-0 opacity-60" aria-hidden="true" />
            </Button>
          </DropdownMenuTrigger>
        </TooltipTrigger>
        <TooltipContent>
          {modelName ? `当前模型：${modelProvider ? `${modelProvider} · ` : ""}${modelName}` : "选择回答模型"}
        </TooltipContent>
      </Tooltip>

      <DropdownMenuContent
        side="top"
        align="end"
        className="max-h-[min(60vh,420px)] w-[min(340px,calc(100vw-2rem))] overflow-y-auto overscroll-contain"
      >
        <DropdownMenuLabel>选择回答模型</DropdownMenuLabel>
        <DropdownMenuRadioGroup value={modelName} onValueChange={(v) => void selectModel(v)}>
          {modelGroups.map(([provider, items], groupIdx) => (
            <DropdownMenuGroup key={provider}>
              {groupIdx > 0 && <DropdownMenuSeparator />}
              <DropdownMenuLabel className="px-2.5 pt-1.5 pb-1 text-[10.5px] font-semibold tracking-wider text-muted-foreground/75 uppercase">
                {provider}
              </DropdownMenuLabel>
              {items.map((option) => (
                <DropdownMenuRadioItem
                  key={option.id}
                  value={option.id}
                  disabled={disabled || switching}
                  className="items-start gap-2 py-2"
                >
                  <span className="min-w-0 flex-1 truncate">{option.id}</span>
                  {option.id === modelName && (
                    <Check className="mt-0.5 size-3.5 shrink-0 text-primary" aria-hidden="true" />
                  )}
                </DropdownMenuRadioItem>
              ))}
            </DropdownMenuGroup>
          ))}
        </DropdownMenuRadioGroup>
        <DropdownMenuSeparator />
        <DropdownMenuItem
          disabled={disabled || busy || models.length < 2}
          onSelect={() => void switchRandomModel()}
        >
          <Shuffle className="mr-2 size-3.5" aria-hidden="true" />
          随机切换模型
        </DropdownMenuItem>
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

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
  draftTurnId?: number | null;
  onDraftTurnIdChange?: (conversationId: string, turnId: number | null) => void;
  streaming: boolean;
  centered?: boolean;
  enableThinking: boolean;
  reasoningEffort: ReasoningEffort;
  onEnableThinkingChange: (enabled: boolean) => void;
  onReasoningEffortChange: (effort: ReasoningEffort) => void;
  ensureConversationId: () => Promise<string | null>;
  contextUsage?: ContextUsageSnapshot | null;
  onSend: (blocks: ComposerDraftBlock[]) => Promise<boolean>;
  onStop: () => void;
}

export const Composer = memo(function Composer({
  conversationId,
  blocks,
  onChangeBlocks,
  onInsertAttachment,
  draftTurnId = null,
  onDraftTurnIdChange,
  streaming,
  centered = false,
  enableThinking,
  reasoningEffort,
  onEnableThinkingChange,
  onReasoningEffortChange,
  ensureConversationId,
  contextUsage = null,
  onSend,
  onStop,
}: ComposerProps) {
  const { currentOption } = useModelSelection();
  const canvasEnabled = useWorkspaceStore((s) => s.canvasEnabled);
  const toggleCanvasMode = useWorkspaceStore((s) => s.toggleCanvasMode);
  const effectiveContextUsage: ContextUsageSnapshot | null = useMemo(() => {
    if (contextUsage && contextUsage.input_budget > 0) return contextUsage;
    if (currentOption && currentOption.input_budget > 0) {
      return {
        model: currentOption.id,
        input_tokens: 0,
        input_budget: currentOption.input_budget,
        context_window: currentOption.context_window,
        exceeds: false,
        breakdown: null,
      };
    }
    return null;
  }, [contextUsage, currentOption]);
  const [uploadingByConv, setUploadingByConv] = useState<Record<string, number>>({});
  const [creatingForUpload, setCreatingForUpload] = useState(0);

  const uploadingCount =
    (conversationId ? (uploadingByConv[conversationId] ?? 0) : 0) + creatingForUpload;
  const totalChars = draftTextLength(blocks);
  const uniqueAttachmentIds = draftUniqueAttachmentIds(blocks);
  const hasAttachments = blocks.some((b) => b.type !== "text");

  const blocksRef = useRef<ComposerDraftBlock[]>(blocks);
  const prevConvIdRef = useRef<string | null>(conversationId);
  const activeCursorRef = useRef<DraftCursorTarget | null>(null);
  const pendingFocusIdRef = useRef<string | null>(null);
  const textareaRefs = useRef<Map<string, HTMLTextAreaElement>>(new Map());
  const uploadBatchRef = useRef(false);

  blocksRef.current = blocks;

  useEffect(() => {
    const prev = prevConvIdRef.current;
    prevConvIdRef.current = conversationId;
    if (prev !== null && prev !== conversationId) {
      activeCursorRef.current = null;
      pendingFocusIdRef.current = null;
    }
  }, [conversationId]);

  useEffect(() => {
    const focusId = pendingFocusIdRef.current;
    if (!focusId) return;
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
  }, [blocks]);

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

  /** 串行受理附件批次：先只读查重，再按当前草稿的 5 个不同附件上限在 POST 前准入。 */
  const uploadFiles = useCallback(
    async (fileList: FileList | File[]) => {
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

      // 限额在 POST 之前按当前草稿判定；并发批次可能读到同一旧快照，必须串行化准入。
      if (uploadBatchRef.current) {
        toast.warning("附件正在上传，请等待当前批次完成");
        return;
      }
      uploadBatchRef.current = true;
      try {
        setCreatingForUpload((n) => n + 1);
        let convId: string | null = null;
        try {
          convId = await ensureConversationId();
        } finally {
          setCreatingForUpload((n) => Math.max(0, n - 1));
        }
        if (!convId) return;

        let currentTarget = prevConvIdRef.current === convId ? activeCursorRef.current : null;
        let uploadTurnId: number | undefined = draftTurnId ?? undefined;
        const knownUniqueIds = new Set(
          prevConvIdRef.current === convId ? draftUniqueAttachmentIds(blocksRef.current) : [],
        );

        for (const file of validFiles) {
          setUploadingByConv((prev) => ({ ...prev, [convId]: (prev[convId] ?? 0) + 1 }));
          try {
            // 先只计算摘要并查询复用；命中已有附件或超限时都不会写入新文件。
            const reusable = await api.lookupAttachment(convId, file);
            const latestIds =
              prevConvIdRef.current === convId
                ? new Set([...knownUniqueIds, ...draftUniqueAttachmentIds(blocksRef.current)])
                : knownUniqueIds;

            let attachment: Attachment;
            if (reusable) {
              if (!canAttachWithinLimit(latestIds, reusable.id)) {
                toast.warning(`单条消息最多附带 ${MAX_ATTACHMENTS_PER_MESSAGE} 个不同附件`);
                continue;
              }
              attachment = reusable;
            } else {
              // 未命中复用说明上传会新建附件，必须先校验名额，禁止先 POST 再丢弃。
              if (latestIds.size >= MAX_ATTACHMENTS_PER_MESSAGE) {
                toast.warning(`单条消息最多附带 ${MAX_ATTACHMENTS_PER_MESSAGE} 个不同附件`);
                continue;
              }
              attachment = await api.uploadAttachment(convId, file, uploadTurnId);
              uploadTurnId = attachment.turn_id;
              onDraftTurnIdChange?.(convId, attachment.turn_id);
            }
            knownUniqueIds.add(attachment.id);
            const nextFocusId = onInsertAttachment(convId, attachment, currentTarget);
            if (nextFocusId) {
              currentTarget = { blockId: nextFocusId, selectionStart: 0, selectionEnd: 0 };
              if (prevConvIdRef.current === convId) {
                pendingFocusIdRef.current = nextFocusId;
                activeCursorRef.current = currentTarget;
              }
            }
            if (attachment.extract_error) {
              toast.warning(
                `《${attachment.filename}》文本提取失败：${formatUserError(attachment.extract_error, "暂无法提取该文件文本")}`,
              );
            }
          } catch (err) {
            toast.error(`${file.name} 上传失败：${formatUserError(err, "请稍后重试")}`);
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
      } finally {
        uploadBatchRef.current = false;
      }
    },
    [draftTurnId, ensureConversationId, onDraftTurnIdChange, onInsertAttachment],
  );

  const acceptMap = useMemo(
    () => ({ "application/octet-stream": ALLOWED_ATTACHMENT_EXTS }),
    [],
  );

  const { getRootProps, getInputProps, isDragActive, open: openFileDialog } = useDropzone({
    noClick: true,
    noKeyboard: true,
    disabled: uploadingCount > 0,
    accept: acceptMap,
    onDrop: (accepted, rejected) => {
      const files = [...accepted, ...rejected.map((r) => r.file)];
      if (files.length > 0) void uploadFiles(files);
    },
  });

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
      if (e.nativeEvent.isComposing || e.keyCode === 229) return;
      e.preventDefault();
      void triggerSend();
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
        {...getRootProps()}
        onSubmit={handleSubmit}
        className={cn(
          "@container composer-surface relative mx-auto w-full max-w-[740px] overflow-hidden rounded-[24px] bg-elevated transition-shadow",
          isDragActive
            ? "bg-accent-soft/45 ring-2 ring-primary/60 ring-dashed"
            : "ring-1 ring-foreground/[0.07] focus-within:ring-2 focus-within:ring-primary/35 dark:ring-white/[0.08]",
        )}
      >
        <input {...getInputProps()} accept={ALLOWED_ATTACHMENT_EXTS.join(",")} />

        {isDragActive && (
          <div className="pointer-events-none absolute inset-0 z-10 flex items-center justify-center gap-2 bg-elevated/90 text-xs font-medium text-accent backdrop-blur-[2px]">
            <Upload className="size-4 shrink-0" aria-hidden="true" />
            <span>释放文件以上传到当前对话（支持文档、代码与图片，单文件 ≤ 10 MB）</span>
          </div>
        )}

        <div
          data-testid="composer-blocks"
          className={cn(
            "px-4 pt-4 pb-1.5",
            hasAttachments && "max-h-[320px] space-y-2.5 overflow-y-auto thin-scrollbar",
          )}
        >
          {blocks.map((block, idx) => {
            if (block.type === "text") {
              const inputId = idx === 0 ? "chat-composer" : `chat-composer-${block.id}`;
              const isOnlyBlock = blocks.length === 1;
              const isLastBlock = idx === blocks.length - 1;
              const placeholder = isOnlyBlock
                ? "今天想探讨什么？支持提问、粘贴截图或拖拽资料…"
                : isLastBlock
                  ? "继续输入后续文字，或再次添加附件（按当前顺序发送）…"
                  : "输入说明文字…";
              return (
                <div key={block.id} data-block-type="text" data-block-index={idx}>
                  <label htmlFor={inputId} className="sr-only">
                    {idx === 0 ? "输入学习问题或创作任务" : `第 ${idx + 1} 段消息文字`}
                  </label>
                  <TextareaAutosize
                    ref={(el) => {
                      if (el) textareaRefs.current.set(block.id, el);
                      else textareaRefs.current.delete(block.id);
                    }}
                    id={inputId}
                    name={idx === 0 ? "content" : `content-${idx}`}
                    minRows={isOnlyBlock ? (centered ? 3 : 2) : 1}
                    maxRows={hasAttachments ? 6 : 9}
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
                    className="block w-full resize-none bg-transparent text-[15px] leading-relaxed text-foreground placeholder:text-muted-foreground focus:outline-none"
                  />
                </div>
              );
            }

            attachmentSeq += 1;
            const currentOrder = attachmentSeq;
            const canMoveUp = idx > 0;
            const canMoveDown = canMoveDraftBlock(blocks, idx, 1);

            return (
              <div
                key={block.id}
                data-block-type={block.type}
                data-block-index={idx}
                data-attachment-id={block.attachment.id}
                className="flex flex-wrap items-center gap-2"
              >
                <Badge variant="secondary" className="h-6 min-w-6 rounded-full px-1.5 font-mono tabular-nums">
                  #{currentOrder}
                </Badge>
                <FileCard
                  filename={block.attachment.filename}
                  size={block.attachment.size}
                  variant="composer"
                  extractError={block.attachment.extract_error}
                  onRemove={() => onChangeBlocks((prev) => removeDraftBlock(prev, block.id))}
                />
                <div className="flex items-center gap-0.5">
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon-xs"
                    disabled={!canMoveUp}
                    aria-label={`上移附件 ${block.attachment.filename}`}
                    title="上移"
                    onClick={() => onChangeBlocks((prev) => moveDraftBlock(prev, block.id, -1))}
                    className="rounded-full text-muted-foreground hover:text-foreground"
                  >
                    <ChevronUp className="size-3.5" aria-hidden="true" />
                  </Button>
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon-xs"
                    disabled={!canMoveDown}
                    aria-label={`下移附件 ${block.attachment.filename}`}
                    title="下移"
                    onClick={() => onChangeBlocks((prev) => moveDraftBlock(prev, block.id, 1))}
                    className="rounded-full text-muted-foreground hover:text-foreground"
                  >
                    <ChevronDown className="size-3.5" aria-hidden="true" />
                  </Button>
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon-xs"
                    aria-label={`再次引用附件 ${block.attachment.filename}`}
                    title="在当前位置再次引用"
                    onClick={() => void handleDuplicateAttachment(block.attachment)}
                    className="rounded-full text-muted-foreground hover:text-foreground"
                  >
                    <CopyPlus className="size-3.5" aria-hidden="true" />
                  </Button>
                </div>
              </div>
            );
          })}
        </div>

        {/* 底部统一创作控制条：左置输入与交互模式（附件/深度思考/画布），右置模型选择与发送；窄屏允许换行避免控件互相遮挡 */}
        <div className="flex flex-wrap items-center justify-between gap-2 px-3 pt-1 pb-2.5">
          <div className="flex min-w-0 items-center gap-1">
            <Tooltip>
              <TooltipTrigger asChild>
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  disabled={uploadingCount > 0}
                  onClick={openFileDialog}
                  aria-label="添加附件"
                  className="h-8 shrink-0 gap-1.5 whitespace-nowrap rounded-full px-2.5 text-xs text-muted-foreground hover:text-foreground"
                >
                  {uploadingCount > 0 ? (
                    <Loader2 className="size-3.5 shrink-0 animate-spin" aria-hidden="true" />
                  ) : (
                    <Paperclip className="size-3.5 shrink-0" aria-hidden="true" />
                  )}
                  <span className={cn(uniqueAttachmentIds.size === 0 && "hidden @[500px]:inline")}>
                    {uploadingCount > 0
                      ? `上传中 (${uploadingCount})…`
                      : uniqueAttachmentIds.size > 0
                        ? `${uniqueAttachmentIds.size}/${MAX_ATTACHMENTS_PER_MESSAGE}`
                        : "附件"}
                  </span>
                </Button>
              </TooltipTrigger>
              <TooltipContent>添加附件（文档、代码或图片，单条最多 {MAX_ATTACHMENTS_PER_MESSAGE} 个）</TooltipContent>
            </Tooltip>

            <ThinkingControl
              enableThinking={enableThinking}
              reasoningEffort={reasoningEffort}
              onEnableThinkingChange={onEnableThinkingChange}
              onReasoningEffortChange={onReasoningEffortChange}
            />

            <Tooltip>
              <TooltipTrigger asChild>
                <Toggle
                  variant="pill"
                  pressed={canvasEnabled}
                  onPressedChange={toggleCanvasMode}
                  aria-label={canvasEnabled ? "关闭画布模式" : "开启画布模式"}
                  className="h-8 shrink-0 gap-1.5 whitespace-nowrap px-2.5 text-xs"
                >
                  <Columns2 className="size-3.5 shrink-0" aria-hidden="true" />
                  <span className="hidden @[440px]:inline">画布</span>
                </Toggle>
              </TooltipTrigger>
              <TooltipContent>
                {canvasEnabled
                  ? "画布模式已开启：图解支持右侧分屏画布（点击关闭，恢复居中展开）"
                  : "开启画布模式：默认居中展开图解，开启后支持右侧分屏画布"}
              </TooltipContent>
            </Tooltip>
          </div>

          <div className="ml-auto flex shrink-0 items-center gap-1.5">
            {totalChars > 200 && (
              <span className="hidden font-mono text-[11px] tabular-nums text-muted-foreground @[460px]:inline">
                {totalChars} / {MAX_TEXT_CHARS}
              </span>
            )}

            {effectiveContextUsage && <ContextUsageBadge usage={effectiveContextUsage} />}

            <ComposerModelSelector disabled={streaming} />

            {streaming ? (
              <Button
                type="button"
                size="sm"
                onClick={onStop}
                aria-label="停止生成"
                className="h-8 rounded-xl bg-foreground px-3 text-background hover:bg-foreground/90"
              >
                <Square className="size-3 fill-current" aria-hidden="true" />
                <span>停止</span>
              </Button>
            ) : (
              <Button
                type="submit"
                size="icon-sm"
                disabled={!canSend}
                aria-label="发送消息"
                className="rounded-xl"
              >
                <ArrowUp className="size-4" aria-hidden="true" />
              </Button>
            )}
          </div>
        </div>
      </form>
    </div>
  );
});
