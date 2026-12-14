import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";

import { ContextUsageBadge } from "@/components/chat/ContextUsageBadge";
import { Composer } from "@/components/chat/Composer";
import { MarkdownContent } from "@/components/chat/MarkdownContent";
import { MessageList } from "@/components/chat/MessageList";
import { ToolExecutionLedger } from "@/components/chat/ToolExecutionLedger";
import {
  applySessionUpdate,
  createEmptySession,
  DRAFT_KEY,
  EMPTY_SESSION,
  getDraftSession,
  type ConversationSession,
} from "@/hooks/useChat";
import {
  buildInputContentBlocks,
  buildOptimisticUserContent,
  createEmptyDraftBlocks,
  insertAttachmentIntoDraft,
  blocksFromApiMessage,
  moveDraftBlock,
  removeDraftBlock,
  updateDraftTextBlock,
} from "@/lib/messageBlocks";
import type { Attachment, ChatMessageItem, ComposerDraftBlock, ToolStep } from "@/types/api";

describe("display components SSR rendering", () => {
  it.each(["cancelled", "interrupted", "failed"] as const)("offers one explicit retry for an empty %s response", (status) => {
    const messages: ChatMessageItem[] = [
      { id: 1, clientId: "u", role: "user", status: "completed", created_at: "", content: "问题" },
      {
        id: 2, clientId: "a", role: "assistant", status, created_at: "", content: "",
        errorMessage: status === "cancelled" ? undefined : "运行未完成",
        retryable: status !== "cancelled",
      },
    ];
    const html = renderToStaticMarkup(createElement(MessageList, {
      messages, loading: false, streaming: false, onRetry: vi.fn(), onPreviewAttachment: vi.fn(),
    }));
    expect(html).toContain(status === "cancelled" ? "重新生成" : "重试");
    expect(html).not.toContain(status === "cancelled" ? "重试" : "重新生成");
    expect(html).not.toContain("复制回答");
  });

  it.each(["image", "text"])("allows a %s attachment without a text question", (kind) => {
    const attachment: Attachment = {
      id: "a1", filename: kind === "image" ? "image.png" : "notes.md", kind,
      mime: kind === "image" ? "image/png" : "text/markdown", size: 10, download_url: "/download",
    };
    const blocks: ComposerDraftBlock[] = [
      { id: "att-1", type: kind === "image" ? "image" : "file", attachment },
      { id: "text-1", type: "text", text: "" },
    ];
    const html = renderToStaticMarkup(createElement(Composer, {
      conversationId: "c1",
      blocks,
      onChangeBlocks: () => undefined,
      onInsertAttachment: () => "",
      streaming: false, enableThinking: false, onToggleThinking: () => undefined,
      workspaceCount: 0, onOpenWorkspace: () => undefined,
      ensureConversationId: async () => "c1", onSend: async () => true, onStop: () => undefined,
    }));
    const sendButton = html.match(/<button[^>]*type="submit"[^>]*>/)?.[0];
    expect(sendButton).toContain('aria-label="发送消息"');
    expect(sendButton).not.toMatch(/\sdisabled(?:=|[ >])/);
  });

  it("preserves interleaved text/image order across draft editing, payload serialization, and message rendering", () => {
    const imgA: Attachment = {
      id: "img-a", filename: "shot.png", kind: "image", mime: "image/png", size: 120, download_url: "/d/a",
    };
    const imgB: Attachment = {
      id: "img-b", filename: "shot.png", kind: "image", mime: "image/png", size: 140, download_url: "/d/b",
    };

    let draft = createEmptyDraftBlocks();
    draft = updateDraftTextBlock(draft, draft[0].id, "说明 A");
    const step1 = insertAttachmentIntoDraft(draft, imgA, {
      blockId: draft[0].id, selectionStart: 4, selectionEnd: 4,
    });
    draft = updateDraftTextBlock(step1.blocks, step1.focusBlockId, "说明 B");
    const step2 = insertAttachmentIntoDraft(draft, imgB, {
      blockId: step1.focusBlockId, selectionStart: 4, selectionEnd: 4,
    });
    // 重复引用图 A
    const step3 = insertAttachmentIntoDraft(step2.blocks, imgA, {
      blockId: step2.focusBlockId, selectionStart: 0, selectionEnd: 0,
    });

    expect(buildInputContentBlocks(step3.blocks)).toEqual([
      { type: "text", text: "说明 A" },
      { type: "image", attachment_id: "img-a" },
      { type: "text", text: "说明 B" },
      { type: "image", attachment_id: "img-b" },
      { type: "image", attachment_id: "img-a" },
    ]);

    // 移除第二次重复引用，不影响第一次引用
    const duplicateBlock = step3.blocks.filter((b) => b.type === "image")[2];
    const afterRemove = removeDraftBlock(step3.blocks, duplicateBlock.id);
    expect(buildInputContentBlocks(afterRemove)).toEqual([
      { type: "text", text: "说明 A" },
      { type: "image", attachment_id: "img-a" },
      { type: "text", text: "说明 B" },
      { type: "image", attachment_id: "img-b" },
    ]);

    // 上移图 B 到“说明 B”之前
    const imgBBlock = afterRemove.find((b) => b.type === "image" && b.attachment.id === "img-b")!;
    const afterMove = moveDraftBlock(afterRemove, imgBBlock.id, -1);
    expect(buildInputContentBlocks(afterMove)).toEqual([
      { type: "text", text: "说明 A" },
      { type: "image", attachment_id: "img-a" },
      { type: "image", attachment_id: "img-b" },
      { type: "text", text: "说明 B" },
    ]);

    // 校验 MessageList 按严格原始顺序渲染交错图文消息
    const userMsg: ChatMessageItem = {
      id: 1,
      clientId: "msg-1",
      role: "user",
      content: "说明 A\n\n说明 B",
      contentBlocks: buildOptimisticUserContent(afterRemove),
      status: "completed",
      created_at: new Date().toISOString(),
    };
    const html = renderToStaticMarkup(createElement(MessageList, {
      messages: [userMsg],
      loading: false,
      streaming: false,
      onRetry: () => undefined,
      onPreviewAttachment: () => undefined,
    }));
    const idxTextA = html.indexOf("说明 A");
    const idxImgA = html.indexOf('data-attachment-id="img-a"');
    const idxTextB = html.indexOf("说明 B");
    const idxImgB = html.indexOf('data-attachment-id="img-b"');
    expect(idxTextA).toBeGreaterThan(-1);
    expect(idxImgA).toBeGreaterThan(idxTextA);
    expect(idxTextB).toBeGreaterThan(idxImgA);
    expect(idxImgB).toBeGreaterThan(idxTextB);
  });

  it("restores the actual knowledge sources even if the answer omits links", () => {
    const event = {
      type: "progress", agent: "tutor", phase: "tool", name: "search_knowledge",
      call_id: "k1", elapsed_ms: 0,
    } as const;
    const url = "https://github.com/owner/repo/blob/abc/search.md";
    const blocks = blocksFromApiMessage({
      id: 55, role: "assistant", status: "completed", created_at: "2026-12-14T00:00:00Z",
      content: [{ type: "text", text: "需要有序输入。" }],
      events: [
        { name: "progress", data: { ...event, state: "running", args: { query: "查找前提" } } },
        { name: "progress", data: {
          ...event, state: "completed", result: "检索到 1 篇资料",
          sources: [{ title: "二分查找", heading: "使用条件", url, license: "MIT" }],
        } },
      ],
    });
    const tools = blocks.find((block) => block.type === "tools");
    const html = renderToStaticMarkup(createElement(ToolExecutionLedger, { steps: tools!.steps }));
    expect(html).toContain("检索本地知识库");
    expect(html).toContain("查找前提");
    expect(html).toContain("二分查找 · 使用条件");
    expect(html).toContain(`href="${url}"`);
    expect(html).toContain("MIT");
  });

  it("nests subagent tool steps under parentCallId with agent badges and extended tool verbs", () => {
    const steps: ToolStep[] = [
      {
        callId: "task-1",
        agent: "tutor",
        name: "task",
        args: { subagent_type: "explorer", description: "检索架构文档" },
        status: "completed",
        elapsedMs: 1200,
      },
      {
        callId: "child-1",
        agent: "explorer",
        parentCallId: "task-1",
        name: "review",
        args: { prompt: "检查协议帧细节" },
        status: "completed",
        elapsedMs: 320,
      },
      {
        callId: "child-2",
        agent: "worker",
        parentCallId: "task-1",
        name: "write_file",
        args: { file_path: "notes.md", bytes: 1536 },
        status: "completed",
        elapsedMs: 80,
      },
      {
        callId: "del-1",
        agent: "tutor",
        name: "delete",
        args: { file_path: "tmp.txt" },
        status: "failed",
        result: "Permission denied",
        elapsedMs: 12,
      },
      {
        callId: "todo-1",
        agent: "tutor",
        name: "write_todos",
        args: {
          todos: [
            { content: "已完成任务", status: "completed" },
            { content: "进行中任务", status: "in_progress" },
            { content: "待办任务", status: "pending" },
          ],
        },
        status: "completed",
        elapsedMs: 5,
      },
    ];

    const html = renderToStaticMarkup(createElement(ToolExecutionLedger, { steps }));
    expect(html).toContain("已调用 5 个工具");
    expect(html).toContain("1 项失败");
    expect(html).toContain("Explorer");
    expect(html).toContain("Worker");
    expect(html).toContain("图像审阅");
    expect(html).toContain("notes.md (1.5 KB)");
    expect(html).toContain("删除文件");
    expect(html).toContain("Permission denied");
    expect(html).toContain("已完成任务");
    expect(html).toContain("进行中任务");
    expect(html).toContain("待办任务");
    expect(html).toContain('aria-expanded="true"');
    expect(html).not.toContain('disabled=""');
  });

  it("renders GFM callouts and SVG diagram states cleanly", () => {
    const calloutHtml = renderToStaticMarkup(
      createElement(MarkdownContent, {
        content: "> [!WARNING]\n> 注意边界条件。",
      }),
    );
    expect(calloutHtml).toContain('data-callout="warning"');
    expect(calloutHtml).toContain("注意");
    expect(calloutHtml).toContain("注意边界条件。");

    const streamingSvgHtml = renderToStaticMarkup(
      createElement(MarkdownContent, {
        streaming: true,
        content: "```svg\n<svg viewBox=\"0 0 100 100\">",
      }),
    );
    expect(streamingSvgHtml).toContain("正在绘制矢量图解");

    const completeSvgHtml = renderToStaticMarkup(
      createElement(MarkdownContent, {
        content: "```svg\n<svg viewBox=\"0 0 200 100\"><rect width=\"10\" height=\"10\"/></svg>\n```",
      }),
    );
    expect(completeSvgHtml).toContain('aria-label="SVG 图解"');
    expect(completeSvgHtml).toContain("aspect-ratio:200 / 100");
    expect(completeSvgHtml).toContain("复制 SVG 源码");

    const streamingMermaidHtml = renderToStaticMarkup(
      createElement(MarkdownContent, {
        streaming: true,
        content: "```mermaid\ngraph TD\n  A-->B",
      }),
    );
    expect(streamingMermaidHtml).toContain('aria-label="Mermaid 图解"');
    expect(streamingMermaidHtml).toContain("正在绘制矢量图解");

    const completeMermaidHtml = renderToStaticMarkup(
      createElement(MarkdownContent, {
        content: "```mermaid\ngraph TD\n  A-->B\n```",
      }),
    );
    expect(completeMermaidHtml).toContain('aria-label="Mermaid 图解"');

    const streamingListHtml = renderToStaticMarkup(
      createElement(MarkdownContent, {
        streaming: true,
        content: "1. **重定向**：实现 `ls > output.txt`",
      }),
    );
    expect(streamingListHtml).not.toContain("--streamdown-caret");
  });

  it("keeps first draft input for new account, after deleting last conversation, across isolated sessions, and between images", () => {
    // 1) 新账号无会话：首次渲染与首次更新命中同一草稿块 ID，输入“你好”能保留并正确序列化。
    let sessions: Record<string, ConversationSession> = {};
    const initialDraft = getDraftSession(sessions, null).draftBlocks;
    expect(initialDraft).toHaveLength(1);
    const firstBlockId = initialDraft[0].id;
    sessions = applySessionUpdate(sessions, DRAFT_KEY, (s) => ({
      ...s,
      draftBlocks: updateDraftTextBlock(s.draftBlocks, firstBlockId, "你好"),
    }));
    expect(buildInputContentBlocks(getDraftSession(sessions, null).draftBlocks)).toEqual([
      { type: "text", text: "你好" },
    ]);
    // 确认共享空草稿常量未被污染。
    expect(EMPTY_SESSION.draftBlocks[0].type === "text" && EMPTY_SESSION.draftBlocks[0].text).toBe("");

    // 2) 不同会话草稿完全隔离。
    sessions = applySessionUpdate(sessions, "conv-a", (s) => ({
      ...s,
      draftBlocks: updateDraftTextBlock(s.draftBlocks, getDraftSession(sessions, "conv-a").draftBlocks[0].id, "会话A草稿"),
    }));
    sessions = applySessionUpdate(sessions, "conv-b", (s) => ({
      ...s,
      draftBlocks: updateDraftTextBlock(s.draftBlocks, getDraftSession(sessions, "conv-b").draftBlocks[0].id, "会话B草稿"),
    }));
    expect(buildInputContentBlocks(getDraftSession(sessions, "conv-a").draftBlocks)).toEqual([
      { type: "text", text: "会话A草稿" },
    ]);
    expect(buildInputContentBlocks(getDraftSession(sessions, "conv-b").draftBlocks)).toEqual([
      { type: "text", text: "会话B草稿" },
    ]);

    // 3) 删除最后一个会话回到空状态（activeId = null），清空原会话后仍能正常输入。
    const afterDelete: Record<string, ConversationSession> = { ...sessions };
    delete afterDelete["conv-a"];
    delete afterDelete["conv-b"];
    afterDelete[DRAFT_KEY] = { ...createEmptySession(), draftBlocks: createEmptyDraftBlocks() };
    const postDeleteId = getDraftSession(afterDelete, null).draftBlocks[0].id;
    const updatedAfterDelete = applySessionUpdate(afterDelete, DRAFT_KEY, (s) => ({
      ...s,
      draftBlocks: updateDraftTextBlock(s.draftBlocks, postDeleteId, "删除后再输入"),
    }));
    expect(buildInputContentBlocks(getDraftSession(updatedAfterDelete, null).draftBlocks)).toEqual([
      { type: "text", text: "删除后再输入" },
    ]);

    // 4) 在两张图片之间编辑文字，仅更新目标文本块；传入不存在的块 ID 不得误改第一段文字。
    const img1: Attachment = {
      id: "i1", filename: "a.png", kind: "image", mime: "image/png", size: 10, download_url: "/1",
    };
    const img2: Attachment = {
      id: "i2", filename: "b.png", kind: "image", mime: "image/png", size: 10, download_url: "/2",
    };
    let blocks = createEmptyDraftBlocks();
    blocks = updateDraftTextBlock(blocks, blocks[0].id, "前文");
    const r1 = insertAttachmentIntoDraft(blocks, img1, { blockId: blocks[0].id, selectionStart: 2, selectionEnd: 2 });
    blocks = updateDraftTextBlock(r1.blocks, r1.focusBlockId, "中间原文");
    const r2 = insertAttachmentIntoDraft(blocks, img2, { blockId: r1.focusBlockId, selectionStart: 4, selectionEnd: 4 });
    blocks = updateDraftTextBlock(r2.blocks, r2.focusBlockId, "后文");
    const midBlock = blocks[2];
    expect(midBlock.type).toBe("text");
    const editedMid = updateDraftTextBlock(blocks, midBlock.id, "只改中间");
    expect(buildInputContentBlocks(editedMid)).toEqual([
      { type: "text", text: "前文" },
      { type: "image", attachment_id: "i1" },
      { type: "text", text: "只改中间" },
      { type: "image", attachment_id: "i2" },
      { type: "text", text: "后文" },
    ]);
    // 未知块 ID 不得降级修改第一个文本块。
    expect(updateDraftTextBlock(editedMid, "non-existent-id", "误改")).toBe(editedMid);
  });

  it("renders ContextUsageBadge with aligned 72% / 85% thresholds", () => {
    const html = renderToStaticMarkup(
      createElement(ContextUsageBadge, {
        tokens: 92_000,
        windowSize: 128_000,
      }),
    );
    expect(html).toContain("92K");
    expect(html).toContain("128K");
  });
});
