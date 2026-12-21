import { describe, expect, it } from "vitest";

import {
  PROFILE_RELATION_META,
  PROFILE_STATUS_META,
  countNodesByStatus,
  filterLearnerProfileGraph,
  getNodeRelationLines,
  layoutLearnerProfileGraph,
} from "@/lib/learnerProfileGraph";
import type { LearnerProfileGraph } from "@/types/api";

const graph: LearnerProfileGraph = {
  nodes: [
    {
      id: "virtual-memory",
      label: "虚拟内存",
      status: "learning",
      is_current_focus: true,
      note: "正在理解地址空间隔离",
    },
    {
      id: "page-table",
      label: "页表",
      status: "weak",
      is_current_focus: true,
      note: "多级页表索引仍有混淆",
    },
    {
      id: "tlb",
      label: "TLB",
      status: "mastered",
      is_current_focus: false,
      note: "命中流程已经掌握",
    },
  ],
  edges: [
    {
      id: "virtual-memory->page-table",
      source: "virtual-memory",
      target: "page-table",
      relation: "prerequisite",
    },
    {
      id: "page-table<->tlb",
      source: "page-table",
      target: "tlb",
      relation: "related",
    },
  ],
};

describe("filterLearnerProfileGraph", () => {
  it("filters nodes by status, focus and search query while pruning hidden edges", () => {
    const weak = filterLearnerProfileGraph(graph, {
      status: "weak",
      query: "",
      focusOnly: false,
    });
    expect(weak.nodes.map((node) => node.id)).toEqual(["page-table"]);
    expect(weak.edges).toEqual([]);

    const focus = filterLearnerProfileGraph(graph, {
      status: "all",
      query: "",
      focusOnly: true,
    });
    expect(focus.nodes.map((node) => node.id)).toEqual(["virtual-memory", "page-table"]);
    expect(focus.edges.map((edge) => edge.id)).toEqual(["virtual-memory->page-table"]);

    const searched = filterLearnerProfileGraph(graph, {
      status: "all",
      query: "  tlb  ",
      focusOnly: false,
    });
    expect(searched.nodes.map((node) => node.id)).toEqual(["tlb"]);
    expect(searched.edges).toEqual([]);
  });

  it("matches query text in labels case-insensitively and in notes", () => {
    const byLabel = filterLearnerProfileGraph(graph, {
      status: "all",
      query: "tlb",
      focusOnly: false,
    });
    expect(byLabel.nodes.map((node) => node.id)).toEqual(["tlb"]);
    const byNote = filterLearnerProfileGraph(graph, {
      status: "all",
      query: "混淆",
      focusOnly: false,
    });
    expect(byNote.nodes.map((node) => node.id)).toEqual(["page-table"]);
  });
});

describe("getNodeRelationLines", () => {
  it("describes prerequisite direction and other relation types", () => {
    expect(getNodeRelationLines("page-table", graph)).toEqual([
      { key: "virtual-memory->page-table", relation: "prerequisite", text: "前置知识：虚拟内存" },
      { key: "page-table<->tlb", relation: "related", text: "相关：TLB" },
    ]);
    expect(getNodeRelationLines("virtual-memory", graph)).toEqual([
      { key: "virtual-memory->page-table", relation: "prerequisite", text: "后续主题：页表" },
    ]);
  });

  it("supports contrast relations and unknown nodes", () => {
    const contrast: LearnerProfileGraph = {
      nodes: [
        { id: "a", label: "进程", status: "learning", is_current_focus: false, note: "" },
        { id: "b", label: "线程", status: "weak", is_current_focus: false, note: "" },
      ],
      edges: [{ id: "a->b", source: "a", target: "b", relation: "contrasts" }],
    };
    expect(getNodeRelationLines("b", contrast)[0]?.text).toBe("易混淆：进程");
    expect(getNodeRelationLines("missing", contrast)).toEqual([]);
  });
});

describe("layoutLearnerProfileGraph", () => {
  it("computes finite deterministic positions for every node", () => {
    const first = layoutLearnerProfileGraph(graph);
    const second = layoutLearnerProfileGraph(graph);
    expect(second).toEqual(first);
    expect(Object.keys(first).sort()).toEqual(["page-table", "tlb", "virtual-memory"]);
    for (const position of Object.values(first)) {
      expect(Number.isFinite(position.x)).toBe(true);
      expect(Number.isFinite(position.y)).toBe(true);
    }
  });

  it("returns an empty layout for an empty graph", () => {
    expect(layoutLearnerProfileGraph({ nodes: [], edges: [] })).toEqual({});
  });
});

describe("profile graph metadata", () => {
  it("counts nodes by status and exposes text-encoded labels", () => {
    expect(countNodesByStatus(graph.nodes)).toEqual({
      all: 3,
      mastered: 1,
      learning: 1,
      weak: 1,
    });
    expect(PROFILE_STATUS_META.mastered.label).toBe("已掌握");
    expect(PROFILE_STATUS_META.learning.badgeClass.length).toBeGreaterThan(0);
    expect(PROFILE_RELATION_META.prerequisite.label).toBe("前置知识");
    expect(PROFILE_RELATION_META.contrasts.dash).toBeTruthy();
  });
});
