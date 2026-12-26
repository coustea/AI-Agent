import { describe, expect, it } from "vitest";

import {
  appendText,
  appendThinking,
  clearTutorModelProgress,
  extractCopyText,
  extractLatestTodos,
  finalizeBlocks,
  summarizeThinkingPreview,
  updateProgress,
  updateTimelineProgress,
} from "@/lib/messageTimeline";
import { toClientMessages } from "@/lib/chatSession";
import type { ChatMessageItem, Message, MessageBlock, ProgressEventData } from "@/types/api";

function toolEvent(call_id: string, name: string, state: ProgressEventData["state"], result?: string, elapsed_ms = 0): ProgressEventData {
  return { type: "progress", agent: "tutor", phase: "tool", call_id, name, state, result, elapsed_ms };
}

function userRow(id: number, content: string, overrides: Partial<Message> = {}): Message {
  return {
    id,
    turn_id: 1,
    role: "user",
    content,
    attachments: [],
    tool_calls: [],
    tool_call_id: "",
    tool_name: "",
    status: "completed",
    run_id: "run-1",
    created_at: "2026-12-15T00:00:00Z",
    ...overrides,
  };
}

function assistantRow(id: number, content: string, overrides: Partial<Message> = {}): Message {
  return {
    id,
    turn_id: 1,
    role: "assistant",
    content,
    attachments: [],
    tool_calls: [],
    tool_call_id: "",
    tool_name: "",
    status: "completed",
    run_id: "run-1",
    created_at: "2026-12-15T00:00:01Z",
    ...overrides,
  };
}

describe("messageBlocks chronological timeline reducer", () => {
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

  it("tracks per-step thinking blocks and closes them when text arrives", () => {
    let blocks: MessageBlock[] = [];
    blocks = appendThinking(blocks, { text: "步1思考" }, 1000);
    blocks = appendText(blocks, { text: "先查一下目录" }, 1400);
    blocks = updateTimelineProgress(blocks, toolEvent("c1", "ls", "running"));
    blocks = updateTimelineProgress(blocks, toolEvent("c1", "ls", "completed", "ok", 5));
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

  it("tracks startedAt and parentCallId across live tool updates", () => {
    let blocks = updateTimelineProgress([], {
      type: "progress",
      agent: "tutor",
      call_id: "task-1",
      phase: "tool",
      name: "task",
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

  it("tracks and clears model progress without removing other callers", () => {
    let progress = updateProgress(undefined, {
      type: "progress", agent: "tutor", call_id: "m1", phase: "model",
      name: "model", state: "running", elapsed_ms: 0,
    }, 1000);
    progress = updateProgress(progress, {
      type: "progress", agent: "worker", parent_call_id: "t1", call_id: "m2", phase: "model",
      name: "model", state: "running", elapsed_ms: 0,
    }, 1000);
    expect(Object.values(progress)).toHaveLength(2);
    expect(clearTutorModelProgress(progress)?.["worker:t1:m2"]).toBeDefined();
    expect(clearTutorModelProgress(progress)?.["tutor::m1"]).toBeUndefined();
  });
});

describe("backend fact message conversion", () => {
  it("converts user attachments and assistant/tool rows into ordered timeline blocks", () => {
    const rows: Message[] = [
      userRow(1, "说明 A\n说明 B", {
        attachments: [{
          block_index: 2,
          text_offset: 4,
          attachment: {
            id: "img-1", turn_id: 1, filename: "shot.png", kind: "image",
            mime: "image/png", size: 120, download_url: "/download",
          },
        }],
      }),
      assistantRow(2, "先查资料", {
        tool_calls: [{ id: "c1", name: "ls", args: { path: "/" }, type: "tool_call" }],
      }),
      {
        id: 3,
        turn_id: 1,
        role: "tool",
        content: "a.md",
        attachments: [],
        tool_calls: [],
        tool_call_id: "c1",
        tool_name: "ls",
        status: "completed",
        run_id: "run-1",
        created_at: "2026-12-15T00:00:02Z",
      },
      assistantRow(4, "最终结论"),
    ];

    const converted = toClientMessages(rows);
    expect(converted).toHaveLength(2);
    const [user, assistant] = converted;
    expect(user.role).toBe("user");
    expect(user.contentBlocks).toMatchObject([
      { type: "text", text: "说明 A" },
      { type: "image", attachment_id: "img-1", attachment: { id: "img-1" } },
      { type: "text", text: "\n说明 B" },
    ]);
    expect(assistant.role).toBe("assistant");
    expect(assistant.id).toBe(4);
    expect(assistant.run_id).toBe("run-1");
    expect(assistant.content).toBe("先查资料\n\n最终结论");
    expect(assistant.blocks).toMatchObject([
      { type: "text", text: "先查资料" },
      {
        type: "tools",
        steps: [{
          agent: "tutor",
          callId: "c1",
          name: "ls",
          args: { path: "/" },
          result: "a.md",
          status: "completed",
        }],
      },
      { type: "text", text: "最终结论" },
    ]);
  });

  it("keeps local thinking and elapsed time when reconciling the same run_id", () => {
    const livePrev: ChatMessageItem[] = [
      {
        id: 2,
        turn_id: 1,
        clientId: "msg-2",
        role: "assistant",
        status: "completed",
        content: "最终回答",
        run_id: "run-9",
        created_at: "2026-12-15T00:00:00Z",
        blocks: [
          { type: "thinking", callId: "c1", text: "先推理再回答", elapsedMs: 1200, streaming: false },
          { type: "text", callId: "c1", text: "最终回答" },
        ],
      },
    ];
    const rows: Message[] = [
      userRow(1, "问题", { run_id: "run-9" }),
      assistantRow(2, "最终回答", { run_id: "run-9" }),
    ];
    const merged = toClientMessages(rows, livePrev);
    expect(merged).toHaveLength(2);
    expect(merged[1].blocks?.[0]).toMatchObject({ type: "thinking", text: "先推理再回答", elapsedMs: 1200 });
    expect(merged[1].blocks?.[1]).toMatchObject({ type: "text", text: "最终回答" });
  });

  it("pairs regenerate answers with the existing user row and preserves failed tool states", () => {
    const rows: Message[] = [
      userRow(1, "问题", { run_id: "run-old" }),
      assistantRow(2, "", {
        run_id: "run-new",
        status: "failed",
        tool_calls: [{ id: "call-1", name: "execute", args: { command: "ls" }, type: "tool_call" }],
      }),
      {
        id: 3,
        turn_id: 1,
        role: "tool",
        content: "Permission denied",
        attachments: [],
        tool_calls: [],
        tool_call_id: "call-1",
        tool_name: "execute",
        status: "failed",
        run_id: "run-new",
        created_at: "2026-12-15T00:00:02Z",
      },
    ];
    const converted = toClientMessages(rows);
    expect(converted.map((item) => item.role)).toEqual(["user", "assistant"]);
    expect(converted[1].run_id).toBe("run-new");
    expect(converted[1].status).toBe("failed");
    expect(converted[1].blocks).toMatchObject([
      { type: "tools", steps: [{ name: "execute", args: { command: "ls" }, result: "Permission denied", status: "failed" }] },
    ]);
  });

  it("merges consecutive multi-round tool calls into a single ledger block when no text intervenes", () => {
    const rows: Message[] = [
      userRow(1, "检索 Raft 资料"),
      assistantRow(2, "", {
        tool_calls: [{ id: "c1", name: "search_knowledge", args: { query: "Raft" }, type: "tool_call" }],
      }),
      {
        id: 3,
        turn_id: 1,
        role: "tool",
        content: "doc-1",
        attachments: [],
        tool_calls: [],
        tool_call_id: "c1",
        tool_name: "search_knowledge",
        status: "completed",
        run_id: "run-1",
        created_at: "2026-12-15T00:00:02Z",
      },
      assistantRow(4, "", {
        tool_calls: [{ id: "c2", name: "read_file", args: { path: "raft.md" }, type: "tool_call" }],
      }),
      {
        id: 5,
        turn_id: 1,
        role: "tool",
        content: "# Raft",
        attachments: [],
        tool_calls: [],
        tool_call_id: "c2",
        tool_name: "read_file",
        status: "completed",
        run_id: "run-1",
        created_at: "2026-12-15T00:00:03Z",
      },
      assistantRow(6, "检索完成"),
    ];

    const converted = toClientMessages(rows);
    expect(converted[1].blocks?.map((b) => b.type)).toEqual(["tools", "text"]);
    expect(converted[1].blocks?.[0]).toMatchObject({
      type: "tools",
      steps: [
        { callId: "c1", name: "search_knowledge", status: "completed" },
        { callId: "c2", name: "read_file", status: "completed" },
      ],
    });
  });

  it("returns only the user item while an active run has no assistant rows yet", () => {
    const converted = toClientMessages([userRow(1, "问题")]);
    expect(converted).toHaveLength(1);
    expect(converted[0].role).toBe("user");
  });

  it("preserves live tool args in updateTimelineProgress and aggregates latest todos", () => {
    let blocks: MessageBlock[] = [];
    blocks = updateTimelineProgress(blocks, {
      type: "progress",
      agent: "tutor",
      phase: "tool",
      call_id: "t1",
      name: "write_todos",
      state: "running",
      elapsed_ms: 0,
      args: {
        todos: [
          { content: "设计方案", status: "in_progress" },
          { content: "编写代码", status: "pending" },
        ],
      },
    });
    blocks = updateTimelineProgress(blocks, {
      type: "progress",
      agent: "tutor",
      phase: "tool",
      call_id: "t1",
      name: "write_todos",
      state: "completed",
      elapsed_ms: 12,
      result: "ok",
    });
    blocks = updateTimelineProgress(blocks, {
      type: "progress",
      agent: "tutor",
      phase: "tool",
      call_id: "t2",
      name: "write_todos",
      state: "running",
      elapsed_ms: 0,
      args: {
        todos: [
          { content: "设计方案", status: "completed" },
          { content: "编写代码", status: "in_progress" },
        ],
      },
    });

    const latest = extractLatestTodos(blocks);
    expect(latest).toEqual([
      { content: "设计方案", status: "completed" },
      { content: "编写代码", status: "in_progress" },
    ]);
  });

  it("restores persisted row.thinking in exact chronological order without duplicating", () => {
    const rows: Message[] = [
      userRow(1, "帮我改代码"),
      assistantRow(2, "", {
        thinking: "先查看目标文件结构。",
        tool_calls: [{ id: "c1", name: "read_file", args: { file_path: "a.py" }, type: "tool_call" }],
      }),
      {
        id: 3,
        turn_id: 1,
        role: "tool",
        content: "print(1)",
        attachments: [],
        tool_calls: [],
        tool_call_id: "c1",
        tool_name: "read_file",
        status: "completed",
        run_id: "run-1",
        created_at: "2026-12-15T00:00:02Z",
      },
      assistantRow(4, "修改完成。", {
        thinking: "已确认问题并完成修复。",
      }),
    ];
    const converted = toClientMessages(rows);
    expect(converted[1].blocks?.map((b) => b.type)).toEqual(["thinking", "tools", "thinking", "text"]);
    expect(converted[1].blocks?.[0]).toMatchObject({ type: "thinking", text: "先查看目标文件结构。" });
    expect(converted[1].blocks?.[2]).toMatchObject({ type: "thinking", text: "已确认问题并完成修复。" });
    expect(summarizeThinkingPreview("## 先查看目标文件结构。\n再修改逻辑")).toBe("先查看目标文件结构。");
  });
});
