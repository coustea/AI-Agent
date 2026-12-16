import { describe, expect, it } from "vitest";

import {
  appendText,
  appendThinking,
  blocksFromApiMessage,
  clearModelProgress,
  extractCopyText,
  finalizeBlocks,
  updateProgress,
  updateTimelineProgress,
} from "@/lib/messageTimeline";
import { toClientMessages } from "@/lib/chatSession";
import type { Message, MessageBlock, ProgressEventData } from "@/types/api";

function toolEvent(call_id: string, name: string, state: ProgressEventData["state"], result?: string, elapsed_ms = 0): ProgressEventData {
  return { type: "progress", agent: "tutor", phase: "tool", call_id, name, state, result, elapsed_ms };
}

describe("messageBlocks chronological timeline reducer", () => {
  it("keeps automatic compaction in order through retries, replay, and copying", () => {
    const progress: ProgressEventData = {
      type: "progress", phase: "summary", agent: "tutor", call_id: "compact-1",
      name: "自动压缩上下文", state: "running", attempt: 1, before_tokens: 28000, elapsed_ms: 0,
    };
    let blocks = appendText([], { text: "已完成检查", call_id: "m1" }, 100);
    blocks = updateTimelineProgress(blocks, progress, 200);
    blocks = updateTimelineProgress(blocks, { ...progress, attempt: 2, attempts: 3, elapsed_ms: 50 }, 250);
    const completed = { ...progress, state: "completed" as const, attempt: 2,
      after_tokens: 12000, summary: "## 当前目标\n继续执行任务", elapsed_ms: 100 };
    blocks = updateTimelineProgress(blocks, completed, 300);
    blocks = appendText(blocks, { text: "最终回答", call_id: "m2" }, 400);
    expect(blocks.map((block) => block.type)).toEqual(["text", "compaction", "text"]);
    expect(blocks[1]).toMatchObject({ type: "compaction", progress: { ...completed, startedAt: 200 } });
    expect(extractCopyText(blocks)).toBe("已完成检查\n\n最终回答");
    const replay = blocksFromApiMessage({ id: 99, role: "assistant", status: "completed",
      created_at: "", content: [{ type: "text", text: "最终回答" }], events: [
        { name: "message", data: { text: "已完成检查", call_id: "m1" } },
        { name: "progress", data: completed },
        { name: "message", data: { text: "最终回答", call_id: "m2" } },
      ] });
    expect(replay.map((block) => block.type)).toEqual(["text", "compaction", "text"]);
    expect(replay[1]).toMatchObject({ type: "compaction", progress: completed });
    const second = updateTimelineProgress(blocks, { ...progress, call_id: "compact-2" }, 500);
    expect(second.filter((block) => block.type === "compaction")).toHaveLength(2);
    const restored = updateTimelineProgress([], { ...progress, elapsed_ms: 5000 }, 10000);
    expect(restored[0]).toMatchObject({ type: "compaction", progress: { startedAt: 5000 } });
  });

  it("closes an interrupted compaction without inventing a successful summary", () => {
    const blocks = updateTimelineProgress([], {
      type: "progress", phase: "summary", agent: "tutor", call_id: "c1",
      name: "自动压缩上下文", state: "running", elapsed_ms: 0,
    }, 100);
    expect(finalizeBlocks(blocks, 200, { status: "interrupted" })[0]).toMatchObject({
      type: "compaction", progress: { state: "failed" },
    });
    expect(finalizeBlocks(blocks, 200, { status: "cancelled" })[0]).toMatchObject({
      type: "compaction", progress: { state: "cancelled" },
    });
  });

  it("preserves interleaved text and merges only adjacent tool calls", () => {
    let blocks: MessageBlock[] = [];
    blocks = appendText(blocks, { text: "我先检查工作区并读资料。" }, 100);
    blocks = updateTimelineProgress(blocks, toolEvent("c1", "ls", "running"));
    blocks = updateTimelineProgress(blocks, toolEvent("c1", "ls", "completed", "a.md", 10));
    blocks = updateTimelineProgress(blocks, toolEvent("c2", "read_file", "running"));
    blocks = updateTimelineProgress(blocks, toolEvent("c2", "read_file", "completed", "# Title", 8));
    blocks = appendText(blocks, { text: "资料已读完，开始写入报告。" }, 200);
    blocks = updateTimelineProgress(blocks, toolEvent("c3", "write_file", "running"));
    blocks = updateTimelineProgress(blocks, toolEvent("c3", "write_file", "completed", "ok", 15));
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
    blocks = updateTimelineProgress(blocks, toolEvent("c1", "ls", "running"));
    blocks = updateTimelineProgress(blocks, toolEvent("c1", "ls", "completed", "ok", 5));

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
    const blocks = updateTimelineProgress([], toolEvent("c1", "execute", "running"));
    expect(finalizeBlocks(blocks, 500, { status: "failed" })).toMatchObject([
      { type: "tools", steps: [{ agent: "tutor", callId: "c1", name: "execute", status: "failed" }] },
    ]);
    const finished = updateTimelineProgress(blocks, toolEvent("c1", "execute", "failed", "exit 1"));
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
    let blocks = updateTimelineProgress([], {
      type: "progress",
      agent: "tutor",
      call_id: "task-1",
      phase: "tool",
      name: "task",
      args: { subagent_type: "explorer", description: "检查目录" },
      state: "running",
      elapsed_ms: 0,
    }, 1000);
    blocks = updateTimelineProgress(blocks, {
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

  it("retains completed prepare detail for checkpoint resume until first content arrives", () => {
    let progress = updateProgress(undefined, {
      type: "progress",
      agent: "tutor",
      call_id: "prepare",
      phase: "prepare",
      name: "准备上下文与附件",
      state: "completed",
      detail: "已从断点恢复，继续执行（保留前序 2 次工具结果）",
      elapsed_ms: 42,
    }, 1000);
    expect(Object.values(progress)).toHaveLength(1);
    expect(Object.values(progress)[0].detail).toContain("已从断点恢复");

    progress = clearModelProgress(progress, "m1") ?? {};
    expect(Object.values(progress)).toHaveLength(0);
  });

  it("preserves elapsedMs and live ThinkingBlock when reconciling loaded messages for the same run_id", () => {
    const livePrev = [
      {
        id: 2,
        clientId: "msg-2",
        role: "assistant" as const,
        status: "completed" as const,
        content: "最终回答",
        run_id: "run-9",
        elapsedMs: 3450,
        created_at: "2026-12-15T00:00:00Z",
        blocks: [
          { type: "thinking" as const, callId: "c1", text: "先推理再回答", elapsedMs: 1200, streaming: false },
          { type: "text" as const, callId: "c1", text: "最终回答" },
        ],
      },
    ];
    const rows: Message[] = [
      {
        id: 2,
        role: "assistant",
        status: "completed",
        content: [{ type: "text", text: "最终回答" }],
        events: [{ name: "message", data: { text: "最终回答", call_id: "c1" } }],
        elapsed_ms: 3450,
        run_id: "run-9",
        created_at: "2026-12-15T00:00:00Z",
      },
    ];
    const merged = toClientMessages(rows, livePrev);
    expect(merged[0].elapsedMs).toBe(3450);
    expect(merged[0].blocks?.[0]).toMatchObject({ type: "thinking", text: "先推理再回答", elapsedMs: 1200 });
    expect(merged[0].blocks?.[1]).toMatchObject({ type: "text", text: "最终回答" });
  });
});
