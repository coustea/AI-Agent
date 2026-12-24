import { describe, expect, it } from "vitest";

import {
  PROFILE_RELATION_META,
  PROFILE_STATUS_META,
  computeNodeDegrees,
  countNodesByStatus,
  filterLearnerProfileGraph,
  getNodeNeighbors,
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

const sixNodeMultiClusterGraph: LearnerProfileGraph = {
  nodes: [
    {
      id: "tcp-handshake",
      label: "TCP 三次握手与状态机",
      status: "learning",
      is_current_focus: false,
      note: "",
    },
    {
      id: "tcp-congestion",
      label: "TCP 拥塞控制与流量控制",
      status: "learning",
      is_current_focus: true,
      note: "",
    },
    {
      id: "http2-http3",
      label: "HTTP/2 与 HTTP/3 核心机制对比",
      status: "learning",
      is_current_focus: true,
      note: "",
    },
    {
      id: "process-thread",
      label: "进程与线程对比",
      status: "learning",
      is_current_focus: false,
      note: "",
    },
    {
      id: "thread-switch",
      label: "线程创建与上下文切换流程",
      status: "learning",
      is_current_focus: false,
      note: "",
    },
    {
      id: "raft-election",
      label: "Raft 领导者选举流程",
      status: "learning",
      is_current_focus: false,
      note: "",
    },
  ],
  edges: [
    {
      id: "tcp-handshake->tcp-congestion",
      source: "tcp-handshake",
      target: "tcp-congestion",
      relation: "prerequisite",
    },
    {
      id: "tcp-handshake<->http2-http3",
      source: "tcp-handshake",
      target: "http2-http3",
      relation: "related",
    },
    {
      id: "process-thread->thread-switch",
      source: "process-thread",
      target: "thread-switch",
      relation: "prerequisite",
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

describe("getNodeNeighbors", () => {
  it("returns structured clickable neighbor entries", () => {
    expect(getNodeNeighbors("page-table", graph)).toEqual([
      {
        key: "virtual-memory->page-table",
        nodeId: "virtual-memory",
        label: "虚拟内存",
        status: "learning",
        relation: "prerequisite",
        roleLabel: "前置知识",
      },
      {
        key: "page-table<->tlb",
        nodeId: "tlb",
        label: "TLB",
        status: "mastered",
        relation: "related",
        roleLabel: "相关",
      },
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
    expect(getNodeNeighbors("b", contrast)[0]).toMatchObject({
      relation: "contrasts",
      roleLabel: "易混淆",
      label: "进程",
    });
    expect(getNodeNeighbors("missing", contrast)).toEqual([]);
  });
});

describe("computeNodeDegrees", () => {
  it("counts incident edges for every node", () => {
    expect(computeNodeDegrees(graph)).toEqual({
      "virtual-memory": 1,
      "page-table": 2,
      tlb: 1,
    });
    expect(computeNodeDegrees(sixNodeMultiClusterGraph)).toEqual({
      "tcp-handshake": 2,
      "tcp-congestion": 1,
      "http2-http3": 1,
      "process-thread": 1,
      "thread-switch": 1,
      "raft-election": 0,
    });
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

  it("returns an empty layout for an empty graph and origin for a single node", () => {
    expect(layoutLearnerProfileGraph({ nodes: [], edges: [] })).toEqual({});
    expect(
      layoutLearnerProfileGraph({
        nodes: [{ id: "solo", label: "单独节点", status: "learning", is_current_focus: false, note: "" }],
        edges: [],
      }),
    ).toEqual({ solo: { x: 0, y: 0 } });
  });

  it("guarantees zero bounding-box overlap on a 6-node multi-cluster graph", () => {
    const positions = layoutLearnerProfileGraph(sixNodeMultiClusterGraph);
    const ids = Object.keys(positions);
    expect(ids.length).toBe(6);
    for (let i = 0; i < ids.length; i += 1) {
      for (let j = i + 1; j < ids.length; j += 1) {
        const a = positions[ids[i]];
        const b = positions[ids[j]];
        const dx = Math.abs(a.x - b.x);
        const dy = Math.abs(a.y - b.y);
        expect(
          dx >= 180 || dy >= 110,
          `nodes ${ids[i]} (${a.x},${a.y}) and ${ids[j]} (${b.x},${b.y}) overlap: dx=${dx}, dy=${dy}`,
        ).toBe(true);
      }
    }
  });

  it("places prerequisite source nodes above their target nodes", () => {
    const simple: LearnerProfileGraph = {
      nodes: [
        { id: "a", label: "前置", status: "mastered", is_current_focus: false, note: "" },
        { id: "b", label: "进阶", status: "learning", is_current_focus: true, note: "" },
      ],
      edges: [{ id: "a->b", source: "a", target: "b", relation: "prerequisite" }],
    };
    const positions = layoutLearnerProfileGraph(simple);
    expect(positions.a.y).toBeLessThan(positions.b.y);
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
    expect(PROFILE_STATUS_META.weak.orbClass.length).toBeGreaterThan(0);
    expect(PROFILE_RELATION_META.prerequisite.label).toBe("前置知识");
    expect(PROFILE_RELATION_META.prerequisite.directed).toBe(true);
    expect(PROFILE_RELATION_META.related.directed).toBe(false);
    expect(PROFILE_RELATION_META.contrasts.dash).toBeTruthy();
  });
});
