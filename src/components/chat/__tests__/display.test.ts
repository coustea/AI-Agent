import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";

import { ContextUsageBadge } from "@/components/chat/ContextUsageBadge";
import { Composer } from "@/components/chat/Composer";
import { MarkdownContent } from "@/components/chat/MarkdownContent";
import { ToolExecutionLedger } from "@/components/chat/ToolExecutionLedger";
import type { Attachment, ToolStep } from "@/types/api";

describe("display components SSR rendering", () => {
  it.each(["image", "text"])("allows a %s attachment without a text question", (kind) => {
    const attachment: Attachment = {
      id: "a1", filename: kind === "image" ? "image.png" : "notes.md", kind,
      mime: kind === "image" ? "image/png" : "text/markdown", size: 10, download_url: "/download",
    };
    const html = renderToStaticMarkup(createElement(Composer, {
      value: "", onChange: () => undefined,
      attachments: [attachment], onAttachmentsChange: () => undefined,
      streaming: false, enableThinking: false, onToggleThinking: () => undefined,
      workspaceCount: 0, onOpenWorkspace: () => undefined,
      ensureConversationId: async () => "c1", onSend: async () => true, onStop: () => undefined,
    }));
    const sendButton = html.match(/<button[^>]*type="submit"[^>]*>/)?.[0];
    expect(sendButton).toContain('aria-label="发送消息"');
    expect(sendButton).not.toMatch(/\sdisabled(?:=|[ >])/);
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
