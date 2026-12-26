// draftBlocks.ts 管理有序多模态草稿块、附件插入上限与移动/规范化规则。
import type {
  Attachment,
  ComposerDraftBlock,
  InputContentBlock,
  MessageContentBlock,
} from "@/types/api";

let draftBlockSeq = 0;

function nextDraftBlockId(prefix: "text" | "att"): string {
  draftBlockSeq += 1;
  return `${prefix}-${draftBlockSeq}`;
}

/** 创建单个可编辑文字块。 */
function createTextDraftBlock(text = ""): ComposerDraftBlock {
  return { id: nextDraftBlockId("text"), type: "text", text };
}

/** 创建默认空草稿块序列（单段空文本）。 */
export function createEmptyDraftBlocks(): ComposerDraftBlock[] {
  return [createTextDraftBlock("")];
}

/** 按指定纯文本初始化草稿块序列。 */
export function createDraftFromText(text: string): ComposerDraftBlock[] {
  return [createTextDraftBlock(text)];
}

/** 将后端/乐观消息的有序内容块还原为可编辑草稿块（用于失败重发）。 */
export function draftBlocksFromUserContent(
  contentBlocks?: MessageContentBlock[],
  fallbackText = "",
): ComposerDraftBlock[] {
  if (!contentBlocks || contentBlocks.length === 0) {
    return createDraftFromText(fallbackText);
  }
  const blocks: ComposerDraftBlock[] = [];
  for (const block of contentBlocks) {
    if (block.type === "text") {
      blocks.push(createTextDraftBlock(block.text));
    } else if (block.attachment) {
      blocks.push({
        id: nextDraftBlockId("att"),
        type: block.attachment.kind === "image" ? "image" : "file",
        attachment: block.attachment,
      });
    }
  }
  if (blocks.length === 0 || blocks[blocks.length - 1].type !== "text") {
    blocks.push(createTextDraftBlock(""));
  }
  return blocks;
}

/** 规范化草稿块：保证至少有一个末尾可编辑文字块，且不会出现相邻的两个文字块。 */
function normalizeDraftBlocks(blocks: ComposerDraftBlock[]): ComposerDraftBlock[] {
  const merged: ComposerDraftBlock[] = [];
  for (const block of blocks) {
    const prev = merged[merged.length - 1];
    if (block.type === "text" && prev?.type === "text") {
      const joined =
        prev.text && block.text
          ? `${prev.text}\n${block.text}`
          : prev.text || block.text;
      merged[merged.length - 1] = { ...prev, text: joined };
    } else {
      merged.push(block);
    }
  }
  if (merged.length === 0 || merged[merged.length - 1].type !== "text") {
    merged.push(createTextDraftBlock(""));
  }
  return merged;
}

export interface DraftCursorTarget {
  blockId: string;
  selectionStart: number;
  selectionEnd: number;
}

/** 在当前光标位置或草稿末尾插入附件块，保留图文交错顺序并支持重复引用同一附件。 */
export function insertAttachmentIntoDraft(
  blocks: ComposerDraftBlock[],
  attachment: Attachment,
  target?: DraftCursorTarget | null,
): { blocks: ComposerDraftBlock[]; focusBlockId: string } {
  const attBlock: ComposerDraftBlock = {
    id: nextDraftBlockId("att"),
    type: attachment.kind === "image" ? "image" : "file",
    attachment,
  };
  const source = blocks.length > 0 ? blocks : createEmptyDraftBlocks();
  const targetIdx = target
    ? source.findIndex((b) => b.id === target.blockId && b.type === "text")
    : -1;

  if (targetIdx >= 0) {
    const current = source[targetIdx];
    if (current.type === "text") {
      const start = Math.max(0, Math.min(target!.selectionStart, current.text.length));
      const end = Math.max(start, Math.min(target!.selectionEnd, current.text.length));
      const before = current.text.slice(0, start);
      const after = current.text.slice(end);
      const replacement: ComposerDraftBlock[] = [];
      if (before.length > 0) {
        replacement.push({ ...current, text: before });
      }
      replacement.push(attBlock);
      const trailingText = createTextDraftBlock(after);
      replacement.push(trailingText);
      const next = [
        ...source.slice(0, targetIdx),
        ...replacement,
        ...source.slice(targetIdx + 1),
      ];
      return { blocks: normalizeDraftBlocks(next), focusBlockId: trailingText.id };
    }
  }

  const next = [...source];
  const last = next[next.length - 1];
  if (last?.type === "text" && last.text.length === 0) {
    next.splice(next.length - 1, 0, attBlock);
    return { blocks: normalizeDraftBlocks(next), focusBlockId: last.id };
  }
  const trailingText = createTextDraftBlock("");
  next.push(attBlock, trailingText);
  return { blocks: normalizeDraftBlocks(next), focusBlockId: trailingText.id };
}

/** 更新草稿中指定文字块的内容。 */
export function updateDraftTextBlock(
  blocks: ComposerDraftBlock[],
  blockId: string,
  text: string,
): ComposerDraftBlock[] {
  let changed = false;
  const next = blocks.map((b) => {
    if (b.id !== blockId || b.type !== "text" || b.text === text) return b;
    changed = true;
    return { ...b, text };
  });
  return changed ? next : blocks;
}

/** 按块 ID 移除指定附件，不影响同一附件在消息中的其他引用，并合并相邻文字块。 */
export function removeDraftBlock(
  blocks: ComposerDraftBlock[],
  blockId: string,
): ComposerDraftBlock[] {
  const filtered = blocks.filter((b) => b.id !== blockId);
  if (filtered.length === blocks.length) return blocks;
  return normalizeDraftBlocks(filtered);
}

/** 判断草稿块能否向指定方向移动；附件不能向下越过末尾空白文字块。 */
export function canMoveDraftBlock(
  blocks: ComposerDraftBlock[],
  idx: number,
  direction: -1 | 1,
): boolean {
  const targetIdx = idx + direction;
  if (targetIdx < 0 || targetIdx >= blocks.length) return false;
  const target = blocks[targetIdx];
  return !(
    direction === 1 &&
    targetIdx === blocks.length - 1 &&
    target.type === "text" &&
    target.text.length === 0
  );
}

/** 将草稿中的附件块向前或向后移动一个位置，保持 DOM 顺序与发送顺序一致。 */
export function moveDraftBlock(
  blocks: ComposerDraftBlock[],
  blockId: string,
  direction: -1 | 1,
): ComposerDraftBlock[] {
  const idx = blocks.findIndex((b) => b.id === blockId);
  if (idx < 0 || !canMoveDraftBlock(blocks, idx, direction)) return blocks;
  const targetIdx = idx + direction;
  const next = [...blocks];
  const [moved] = next.splice(idx, 1);
  next.splice(targetIdx, 0, moved);
  return normalizeDraftBlocks(next);
}

/** 统计草稿中所有文字块的总字符长度。 */
export function draftTextLength(blocks: ComposerDraftBlock[]): number {
  return blocks.reduce((sum, b) => (b.type === "text" ? sum + b.text.length : sum), 0);
}

/** 提取草稿中去重后的附件 ID 集合。 */
export function draftUniqueAttachmentIds(blocks: ComposerDraftBlock[]): Set<string> {
  const ids = new Set<string>();
  for (const b of blocks) {
    if (b.type !== "text") ids.add(b.attachment.id);
  }
  return ids;
}

/** 按精确编辑顺序序列化为后端 `POST /runs` 所需的 `InputContentBlock[]`。 */
export function buildInputContentBlocks(blocks: ComposerDraftBlock[]): InputContentBlock[] {
  const result: InputContentBlock[] = [];
  for (const block of blocks) {
    if (block.type === "text") {
      const trimmed = block.text.trim();
      if (trimmed) {
        result.push({ type: "text", text: trimmed });
      }
    } else {
      result.push({
        type: block.attachment.kind === "image" ? "image" : "file",
        attachment_id: block.attachment.id,
      });
    }
  }
  return result;
}

/** 按精确编辑顺序生成乐观展示用的 `MessageContentBlock[]`，与服务端历史结构一致。 */
export function buildOptimisticUserContent(blocks: ComposerDraftBlock[]): MessageContentBlock[] {
  const result: MessageContentBlock[] = [];
  for (const block of blocks) {
    if (block.type === "text") {
      const trimmed = block.text.trim();
      if (trimmed) {
        result.push({ type: "text", text: trimmed });
      }
    } else {
      const att = block.attachment;
      result.push({
        type: att.kind === "image" ? "image" : "file",
        attachment_id: att.id,
        attachment: {
          id: att.id,
          turn_id: att.turn_id,
          filename: att.filename,
          kind: att.kind,
          mime: att.mime,
          size: att.size,
          download_url: att.download_url,
        },
      });
    }
  }
  return result;
}

/** 判断草稿是否包含可发送的非空文字或附件块。 */
export function hasDraftContent(blocks: ComposerDraftBlock[]): boolean {
  return buildInputContentBlocks(blocks).length > 0;
}
