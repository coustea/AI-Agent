import { describe, expect, it } from "vitest";

import {
  appendText,
  appendThinking,
  blocksFromApiMessage,
  extractCopyText,
  finalizeBlocks,
  updateTool,
} from "@/lib/messageBlocks";
import type { Message, MessageBlock, ProgressEventData } from "@/types/api";

function toolEvent(call_id: string, name: string, state: ProgressEventData["state"], result?: string, elapsed_ms = 0): ProgressEventData {
  return { type: "progress", agent: "tutor", phase: "tool", call_id, name, state, result, elapsed_ms };
}

describe("messageBlocks chronological timeline reducer", () => {
  it("preserves interleaved text and merges only adjacent tool calls", () => {
    let blocks: MessageBlock[] = [];
    blocks = appendText(blocks, { text: "我先检查工作区并读资料。" }, 100);
    blocks = updateTool(blocks, toolEvent("c1", "ls", "running"));
    blocks = updateTool(blocks, toolEvent("c1", "ls", "completed", "a.md", 10));
    blocks = updateTool(blocks, toolEvent("c2", "read_file", "running"));
    blocks = updateTool(blocks, toolEvent("c2", "read_file", "completed", "# Title", 8));
    blocks = appendText(blocks, { text: "资料已读完，开始写入报告。" }, 200);
    blocks = updateTool(blocks, toolEvent("c3", "write_file", "running"));
    blocks = updateTool(blocks, toolEvent("c3", "write_file", "completed", "ok", 15));
    blocks = appendText(blocks, { text: "报告已生成！" }, 300);

    expect(blocks.map((b) => b.type)).toEqual(["text", "tools", "text", "tools", "text"]);
    expect(blocks[0]).toEqual({ type: "text", text: "我先检查工作区并读资料。" });
    expect(blocks[1]).toMatchObject({
      type: "tools",
      steps: [
        { agent: "tutor", callId: "c1", name: "ls", result: "a.md", elapsedMs: 10, status: "completed" },
        { agent: "tutor", callId: "c2", name: "read_file", result: "# Title", elapsedMs: 8, status: "completed" },
      ],
    });
    expect(blocks[2]).toEqual({ type: "text", text: "资料已读完，开始写入报告。" });
    expect(blocks[3]).toMatchObject({
      type: "tools",
      steps: [{ agent: "tutor", callId: "c3", name: "write_file", result: "ok", elapsedMs: 15, status: "completed" }],
    });
    expect(blocks[4]).toEqual({ type: "text", text: "报告已生成！" });
    expect(extractCopyText(blocks)).toBe(
      "我先检查工作区并读资料。\n\n资料已读完，开始写入报告。\n\n报告已生成！",
    );
  });

  it("tracks per-step thinking blocks and resets only the retried step", () => {
    let blocks: MessageBlock[] = [];
    blocks = appendThinking(blocks, { text: "步1思考" }, 1000);
    blocks = appendText(blocks, { text: "先查一下目录" }, 1400);
    blocks = updateTool(blocks, toolEvent("c1", "ls", "running"));
    blocks = updateTool(blocks, toolEvent("c1", "ls", "completed", "ok", 5));

    // 步 2 发出残片后发生同一步模型重试（后端按 LIFO 发 message reset -> thinking reset）
    blocks = appendThinking(blocks, { text: "残片思路", call_id: "retry" }, 2000);
    blocks = appendText(blocks, { text: "残片正文", call_id: "retry" }, 2300);
    blocks = appendText(blocks, { text: "", reset: true, call_id: "retry" }, 2400);
    blocks = appendThinking(blocks, { text: "", reset: true, call_id: "retry" }, 2400);

    // 步 2 重试成功
    blocks = appendThinking(blocks, { text: "完整思路" }, 2500);
    blocks = appendText(blocks, { text: "最终回答" }, 3100);
    blocks = finalizeBlocks(blocks, 3200);

    expect(blocks).toMatchObject([
      { type: "thinking", text: "步1思考", startedAt: 1000, elapsedMs: 400, streaming: false },
      { type: "text", text: "先查一下目录" },
      { type: "tools", steps: [{ agent: "tutor", callId: "c1", name: "ls", result: "ok", elapsedMs: 5, status: "completed" }] },
      { type: "thinking", text: "完整思路", startedAt: 2500, elapsedMs: 600, streaming: false },
      { type: "text", text: "最终回答" },
    ]);
  });

  it("preserves partial blocks on abort and falls back only when completely empty", () => {
    const partial = finalizeBlocks(
      [
        { type: "text", text: "前文已流出" },
        { type: "tools", steps: [{ agent: "tutor", callId: "c1", name: "execute", status: "running" }] },
      ],
      500,
      { fallbackText: "[本轮生成已停止]", status: "cancelled" },
    );
    expect(partial).toEqual([
      { type: "text", text: "前文已流出" },
      { type: "tools", steps: [{ agent: "tutor", callId: "c1", name: "execute", status: "cancelled" }] },
    ]);

    const empty = finalizeBlocks([], 500, { fallbackText: "[本轮生成已停止]" });
    expect(empty).toEqual([{ type: "text", text: "[本轮生成已停止]" }]);
  });

  it("preserves tool errors and marks unfinished tools as failed", () => {
    const blocks = updateTool([], toolEvent("c1", "execute", "running"));
    expect(finalizeBlocks(blocks, 500, { status: "failed" })).toMatchObject([
      { type: "tools", steps: [{ agent: "tutor", callId: "c1", name: "execute", status: "failed" }] },
    ]);
    const finished = updateTool(blocks, toolEvent("c1", "execute", "failed", "exit 1"));
    expect(finalizeBlocks(finished)).toEqual(finished);
  });

  it("restores ordered history blocks without thinking from API messages", () => {
    const msg: Message = {
      id: 42,
      role: "assistant",
      content: [{ type: "text", text: "最终结论" }],
      status: "completed",
      created_at: "2026-11-27T00:00:00Z",
      events: [
        { name: "message", data: { text: "先检索资料", call_id: "m1" } },
        { name: "progress", data: { ...toolEvent("t1", "web_search", "running"), args: { query: "gdp" } } },
        { name: "progress", data: toolEvent("t1", "web_search", "completed", "135万亿", 120) },
        { name: "message", data: { text: "失效残片", call_id: "m2" } },
        { name: "message", data: { text: "", reset: true, call_id: "m2" } },
        { name: "message", data: { text: "最终结论", call_id: "m2" } },
      ],
    };

    expect(blocksFromApiMessage(msg)).toMatchObject([
      { type: "text", text: "先检索资料", callId: "m1" },
      {
        type: "tools",
        steps: [{ agent: "tutor", callId: "t1", name: "web_search", args: {query: "gdp"}, result: "135万亿", elapsedMs: 120, status: "completed" }],
      },
      { type: "text", text: "最终结论", callId: "m2" },
    ]);
  });

  it("restores cancelled tool states and text content when no model chunks arrived", () => {
    const msg: Message = {
      id: 43,
      role: "assistant",
      content: [{ type: "text", text: "[本轮生成已停止]" }],
      status: "cancelled",
      created_at: "2026-12-04T00:00:00Z",
      events: [{ name: "progress", data: toolEvent("t1", "execute", "running") }],
    };
    expect(blocksFromApiMessage(msg)).toMatchObject([
      { type: "tools", steps: [{ callId: "t1", status: "cancelled" }] },
    ]);
    expect(blocksFromApiMessage({ ...msg, status: "interrupted" })).toMatchObject([
      { type: "tools", steps: [{ callId: "t1", status: "failed" }] },
    ]);
    expect(blocksFromApiMessage({ ...msg, events: [] })).toEqual([
      { type: "text", text: "[本轮生成已停止]" },
    ]);
  });

  it("tracks startedAt and parentCallId across live tool updates", () => {
    let blocks = updateTool([], {
      type: "progress",
      agent: "tutor",
      call_id: "task-1",
      phase: "tool",
      name: "task",
      args: { subagent_type: "explorer", description: "检查目录" },
      state: "running",
      elapsed_ms: 0,
    }, 1000);
    blocks = updateTool(blocks, {
      type: "progress",
      agent: "explorer",
      parent_call_id: "task-1",
      call_id: "glob-1",
      phase: "tool",
      name: "glob",
      args: { pattern: "**/*.ts" },
      state: "completed",
      result: "src/App.tsx",
      elapsed_ms: 25,
    }, 1050);
    expect(blocks).toMatchObject([
      {
        type: "tools",
        steps: [
          { callId: "task-1", agent: "tutor", startedAt: 1000, status: "running" },
          { callId: "glob-1", agent: "explorer", parentCallId: "task-1", status: "completed", elapsedMs: 25 },
        ],
      },
    ]);
  });
});
