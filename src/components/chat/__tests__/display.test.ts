// display.test.ts 以 SSR 渲染验证消息流、错误卡片、思考控件与工具账本展示。
import { createElement, type ReactElement } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";

import { Composer } from "@/components/chat/Composer";
import { MarkdownContent } from "@/components/chat/MarkdownContent";
import { MessageErrorCard } from "@/components/chat/MessageErrorCard";
import { MessageList } from "@/components/chat/MessageList";
import { ThinkingControl } from "@/components/chat/ThinkingControl";
import { ToolExecutionLedger } from "@/components/chat/ToolExecutionLedger";
import { VisualBlockFrame } from "@/components/chat/VisualBlockFrame";
import { TooltipProvider } from "@/components/ui/tooltip";
import { useWorkspaceStore } from "@/stores/workspaceStore";
import {
  applySessionUpdate,
  createEmptySession,
  DRAFT_KEY,
  EMPTY_SESSION,
  getDraftSession,
  type ConversationSession,
} from "@/lib/chatSession";
import {
  buildInputContentBlocks,
  buildOptimisticUserContent,
  createEmptyDraftBlocks,
  insertAttachmentIntoDraft,
  moveDraftBlock,
  removeDraftBlock,
  updateDraftTextBlock,
} from "@/lib/draftBlocks";
import type { Attachment, ChatMessageItem, ComposerDraftBlock, ToolStep } from "@/types/api";

/** 为依赖 QueryClient 与 Tooltip 上下文的组件提供独立 SSR 测试包装。 */
function renderWithProviders(element: ReactElement): string {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return renderToStaticMarkup(
    createElement(
      QueryClientProvider,
      { client },
      createElement(TooltipProvider, null, element),
    ),
  );
}

describe("display components SSR rendering", () => {
  it("keeps the draft editable while streaming replaces the send action with stop", () => {
    const html = renderWithProviders(createElement(Composer, {
      conversationId: "c1", blocks: [{ id: "draft", type: "text", text: "保留的草稿" }],
      onChangeBlocks: vi.fn(), onInsertAttachment: () => "", streaming: true,
      enableThinking: false, reasoningEffort: "medium",
      onEnableThinkingChange: vi.fn(), onReasoningEffortChange: vi.fn(),
      ensureConversationId: async () => "c1", onSend: async () => true, onStop: vi.fn(),
    }));
    expect(html).toContain("保留的草稿");
    expect(html).toContain('aria-label="停止生成"');
    expect(html).toContain('aria-label="开启画布模式"');
    expect(html).toContain('aria-label="选择模型"');
    expect(html).not.toContain('type="submit"');
    expect(html.match(/<textarea[^>]*>/)?.[0]).not.toContain("disabled");
  });

  it.each(["cancelled", "interrupted", "failed"] as const)("offers resume and regenerate actions for an empty %s response", (status) => {
    const messages: ChatMessageItem[] = [
      { id: 1, clientId: "u", role: "user", status: "completed", created_at: "", content: "问题" },
      {
        id: 2, clientId: "a", role: "assistant", status, created_at: "", content: "",
        errorMessage: status === "cancelled" ? undefined : "运行未完成",
      },
    ];
    const html = renderToStaticMarkup(createElement(MessageList, {
      messages, loading: false, streaming: false, onRetry: vi.fn(), onPreviewAttachment: vi.fn(),
    }));
    expect(html).toContain("继续执行");
    expect(html).toContain("重新生成");
    expect(html).not.toContain("复制回答");
  });

  it("summarizes permission failures and keeps diagnostics expandable", () => {
    const html = renderToStaticMarkup(createElement(MessageErrorCard, {
      message: "生成失败：OpenAIPermissionDeniedError: Error code: 403\n模型调用最终失败：attempt=1/9",
      runId: "run-test",
      showActions: true,
      onContinue: vi.fn(),
      onRegenerate: vi.fn(),
    }));
    expect(html).toContain("模型调用被拒绝");
    expect(html).toContain("模型鉴权失败");
    expect(html).toContain("查看错误详情");
    expect(html).toContain("OpenAIPermissionDeniedError: Error code: 403");
    expect(html).toContain("复制错误信息");
    expect(html).toContain("继续执行");
    expect(html).toContain("重新生成");
  });

  it("classifies over-budget errors before numeric permission or rate-limit patterns", () => {
    const html = renderToStaticMarkup(createElement(MessageErrorCard, {
      message: "input tokens 4032 exceed input budget 115000",
      runId: null,
      showActions: false,
      onContinue: vi.fn(),
      onRegenerate: vi.fn(),
    }));
    expect(html).toContain("输入超过上下文预算");
    expect(html).not.toContain("模型鉴权失败");
  });

  it("renders backend-pushed model progress in StreamingStatusPill", () => {
    const messages: ChatMessageItem[] = [
      { id: 1, clientId: "u", role: "user", status: "completed", created_at: "", content: "写文档" },
      {
        id: 2,
        clientId: "a",
        role: "assistant",
        status: "streaming",
        created_at: "",
        content: "",
        blocks: [{ type: "text", text: "准备中" }],
        progress: {
          "tutor::m1": {
            type: "progress",
            agent: "tutor",
            call_id: "m1",
            phase: "model",
            name: "model",
            state: "running",
            elapsed_ms: 4200,
          },
        },
      },
    ];
    const html = renderToStaticMarkup(createElement(MessageList, {
      messages, loading: false, streaming: true, onRetry: vi.fn(), onPreviewAttachment: vi.fn(),
    }));
    expect(html).toContain("等待模型响应");
    expect(html).toContain("4.2 s");
    expect(html).toContain("等待模型");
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
    const html = renderWithProviders(createElement(Composer, {
      conversationId: "c1",
      blocks,
      onChangeBlocks: () => undefined,
      onInsertAttachment: () => "",
      streaming: false,
      enableThinking: false, reasoningEffort: "high",
      onEnableThinkingChange: () => undefined, onReasoningEffortChange: () => undefined,
      ensureConversationId: async () => "c1", onSend: async () => true, onStop: () => undefined,
    }));
    const sendButton = html.match(/<button[^>]*type="submit"[^>]*>/)?.[0];
    expect(sendButton).toContain('aria-label="发送消息"');
    expect(sendButton).not.toMatch(/\sdisabled(?:=|[ >])/);
  });

  it("renders the thinking toggle and only reveals effort selector when enabled", () => {
    const off = renderWithProviders(createElement(ThinkingControl, {
      enableThinking: false,
      reasoningEffort: "medium",
      onEnableThinkingChange: vi.fn(),
      onReasoningEffortChange: vi.fn(),
    }));
    expect(off).toContain("深度思考");
    expect(off).not.toContain('aria-label="思考强度：中"');
    const on = renderWithProviders(createElement(ThinkingControl, {
      enableThinking: true,
      reasoningEffort: "xhigh",
      onEnableThinkingChange: vi.fn(),
      onReasoningEffortChange: vi.fn(),
    }));
    expect(on).toContain('aria-pressed="true"');
    expect(on).toContain('aria-label="思考强度：很高"');
    expect(on).toContain("很高");
    expect(on).not.toMatch(/<button[^>]*disabled[^>]*aria-label="思考强度：很高"/);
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

  it("renders the actual knowledge sources even if the answer omits links", () => {
    const url = "https://github.com/owner/repo/blob/abc/search.md";
    const html = renderToStaticMarkup(
      createElement(ToolExecutionLedger, {
        steps: [
          {
            callId: "k1",
            agent: "tutor",
            name: "search_knowledge",
            args: { query: "查找前提" },
            status: "completed",
            result: "检索到 1 篇资料",
            sources: [{ title: "二分查找", heading: "使用条件", url, license: "MIT" }],
          },
        ],
      }),
    );
    expect(html).toContain("检索本地知识库");
    expect(html).toContain("查找前提");
    expect(html).toContain("二分查找 · 使用条件");
    expect(html).toContain(`href="${url}"`);
    expect(html).toContain("MIT");

    const personalHtml = renderToStaticMarkup(
      createElement(ToolExecutionLedger, {
        steps: [
          {
            callId: "pk1",
            agent: "tutor",
            name: "search_knowledge",
            args: { query: "虚拟内存" },
            status: "completed",
            result: "命中 1 条个人资料",
            sources: [
              {
                title: "os-notes.pdf",
                heading: "分页机制",
                url: "",
                license: "个人资料",
                source_type: "personal",
                collection_name: "操作系统 408",
              },
            ],
          },
        ],
      }),
    );
    expect(personalHtml).toContain("个人知识库 · 操作系统 408");
    expect(personalHtml).toContain("os-notes.pdf · 分页机制");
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
    expect(html).toContain("任务进度");
    expect(html).toContain("1 / 3");
    expect(html).toContain('aria-expanded="true"');
    expect(html).not.toContain('disabled=""');
  });

  it("renders GFM callouts and unified preview/code diagram blocks cleanly", () => {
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
    expect(streamingSvgHtml).toContain("预览");
    expect(streamingSvgHtml).toContain("代码");

    const completeSvgHtml = renderToStaticMarkup(
      createElement(MarkdownContent, {
        content: "```svg\n<svg viewBox=\"0 0 200 100\"><rect width=\"10\" height=\"10\"/></svg>\n```",
      }),
    );
    expect(completeSvgHtml).toContain('aria-label="SVG 图解"');
    expect(completeSvgHtml).toContain("aspect-ratio:200 / 100");
    expect(completeSvgHtml).toContain("复制 SVG 源码");
    expect(completeSvgHtml).toContain('aria-label="切换预览与代码"');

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
    expect(completeMermaidHtml).toContain('aria-label="切换预览与代码"');

    // 带 <style> 的标准 html 代码块：流式阶段展示骨架而不挂载 iframe，闭合后默认预览态渲染隔离沙箱
    const streamingVisualHtml = renderToStaticMarkup(
      createElement(MarkdownContent, {
        streaming: true,
        content: "```html\n<style>.box{display:grid}</style><div class='box'>A",
      }),
    );
    expect(streamingVisualHtml).toContain("正在构建交互式图解");
    expect(streamingVisualHtml).not.toContain("<iframe");

    const completeVisualHtml = renderToStaticMarkup(
      createElement(MarkdownContent, {
        content: "```html\n<style>.box{display:grid}</style><div class='box'>A</div>\n```",
      }),
    );
    expect(completeVisualHtml).toContain('aria-label="HTML 图解"');
    expect(completeVisualHtml).toContain('sandbox="allow-scripts"');
    expect(completeVisualHtml).toContain("HTML 图解");
    expect(completeVisualHtml).toContain('aria-label="切换预览与代码"');
    expect(completeVisualHtml).toContain('aria-label="重置 HTML 沙箱"');
    expect(completeVisualHtml).toContain('aria-label="在新标签页中打开 HTML"');
    expect(completeVisualHtml).toContain('aria-label="居中展开查看"');
    expect(completeVisualHtml).not.toContain('aria-label="在画布中展开"');

    // 验证 workspaceStore 画布模式开关与展开形态切换，以及画布模式下的顶栏展开入口
    const store = useWorkspaceStore.getState();
    expect(store.canvasEnabled).toBe(false);
    store.openHtmlArtifact({ title: "交互图解", code: "<div>A</div>" });
    expect(useWorkspaceStore.getState().canvasPresentation).toBe("centered");
    store.toggleCanvasMode();
    expect(useWorkspaceStore.getState().canvasEnabled).toBe(true);
    store.openHtmlArtifact({ title: "交互图解", code: "<div>A</div>" });
    expect(useWorkspaceStore.getState().canvasPresentation).toBe("sidecar");
    store.toggleCanvasMode();
    expect(useWorkspaceStore.getState().canvasEnabled).toBe(false);
    expect(useWorkspaceStore.getState().canvasArtifact).toBeNull();

    const canvasModeHtml = renderToStaticMarkup(
      createElement(VisualBlockFrame, {
        label: "HTML 图解",
        title: "交互图解",
        ariaLabel: "HTML 图解",
        code: "<div>A</div>",
        highlightLanguage: "html",
        mode: "preview",
        onModeChange: vi.fn(),
        copyLabel: "复制 HTML 源码",
        onExpand: vi.fn(),
        expandVariant: "canvas",
        children: createElement("div", null, "A"),
      }),
    );
    expect(canvasModeHtml).toContain("交互图解");
    expect(canvasModeHtml).toContain('aria-label="在画布中展开"');
    expect(canvasModeHtml).not.toContain('aria-label="居中展开查看"');

    // 纯标签 HTML 教学片段：默认代码态，不自动挂载 iframe，但保留右上角「预览 | 代码」切换
    const snippetHtml = renderToStaticMarkup(
      createElement(MarkdownContent, {
        content: "```html\n<form><input type=\"text\" /><button>提交</button></form>\n```",
      }),
    );
    expect(snippetHtml).toContain('aria-label="切换预览与代码"');
    expect(snippetHtml).not.toContain("<iframe");
    expect(snippetHtml).toContain("&lt;form&gt;");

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
});
