// learnerProfileGraph.ts 负责学习画像图的纯数据转换、筛选、稳定布局与关系描述。
import { forceCenter, forceCollide, forceLink, forceManyBody, forceSimulation, forceX, forceY } from "d3-force";
import type { SimulationLinkDatum, SimulationNodeDatum } from "d3-force";

import type {
  LearnerProfileGraph,
  ProfileEdgeRelation,
  ProfileGraphNode,
  ProfileNodeStatus,
} from "@/types/api";

export interface ProfileStatusMeta {
  label: string;
  nodeClass: string;
  badgeClass: string;
  dotClass: string;
}

export const PROFILE_STATUS_META: Record<ProfileNodeStatus, ProfileStatusMeta> = {
  mastered: {
    label: "已掌握",
    nodeClass: "ring-emerald-600/25 dark:ring-emerald-400/25",
    badgeClass: "bg-emerald-500/12 text-emerald-700 dark:text-emerald-300",
    dotClass: "bg-emerald-500",
  },
  learning: {
    label: "学习中",
    nodeClass: "ring-sky-600/25 dark:ring-sky-400/25",
    badgeClass: "bg-sky-500/12 text-sky-700 dark:text-sky-300",
    dotClass: "bg-sky-500",
  },
  weak: {
    label: "待加强",
    nodeClass: "ring-amber-600/30 dark:ring-amber-400/30",
    badgeClass: "bg-amber-500/14 text-amber-800 dark:text-amber-300",
    dotClass: "bg-amber-500",
  },
};

export const PROFILE_RELATION_META: Record<
  ProfileEdgeRelation,
  { label: string; color: string; dash?: string }
> = {
  prerequisite: { label: "前置知识", color: "var(--accent)" },
  related: { label: "相关", color: "var(--muted-foreground)", dash: "5 4" },
  contrasts: { label: "易混淆", color: "var(--destructive)", dash: "2 4" },
};

export const PROFILE_STATUS_FILTERS: { value: "all" | ProfileNodeStatus; label: string }[] = [
  { value: "all", label: "全部" },
  { value: "mastered", label: "已掌握" },
  { value: "learning", label: "学习中" },
  { value: "weak", label: "待加强" },
];

export interface ProfileGraphFilter {
  status: "all" | ProfileNodeStatus;
  query: string;
  focusOnly: boolean;
}

export interface NodePosition {
  x: number;
  y: number;
}

/** 按状态、关键词与当前关注筛选节点，并保留两端都可见的边。 */
export function filterLearnerProfileGraph(
  graph: LearnerProfileGraph,
  filter: ProfileGraphFilter,
): LearnerProfileGraph {
  const query = filter.query.trim().toLowerCase();
  const nodes = graph.nodes.filter((node) => {
    if (filter.status !== "all" && node.status !== filter.status) return false;
    if (filter.focusOnly && !node.is_current_focus) return false;
    if (!query) return true;
    return (
      node.label.toLowerCase().includes(query) ||
      node.note.toLowerCase().includes(query)
    );
  });
  const visible = new Set(nodes.map((node) => node.id));
  return {
    nodes,
    edges: graph.edges.filter((edge) => visible.has(edge.source) && visible.has(edge.target)),
  };
}

/** 返回指定节点的关联主题列表，供只读详情面板展示。 */
export function getNodeRelationLines(nodeId: string, graph: LearnerProfileGraph): {
  key: string;
  relation: ProfileEdgeRelation;
  text: string;
}[] {
  const labels = new Map(graph.nodes.map((node) => [node.id, node.label]));
  const lines = [];
  for (const edge of graph.edges) {
    if (edge.source !== nodeId && edge.target !== nodeId) continue;
    const otherId = edge.source === nodeId ? edge.target : edge.source;
    const otherLabel = labels.get(otherId);
    if (!otherLabel) continue;
    let text: string;
    if (edge.relation === "prerequisite") {
      text = edge.target === nodeId
        ? `前置知识：${otherLabel}`
        : `后续主题：${otherLabel}`;
    } else if (edge.relation === "related") {
      text = `相关：${otherLabel}`;
    } else {
      text = `易混淆：${otherLabel}`;
    }
    lines.push({ key: edge.id, relation: edge.relation, text });
  }
  return lines;
}

/** 以固定节点顺序与确定性初始位置计算力导向布局，不向服务端写入坐标。 */
export function layoutLearnerProfileGraph(graph: LearnerProfileGraph): Record<string, NodePosition> {
  const sorted = [...graph.nodes].sort((a, b) => a.id.localeCompare(b.id));
  if (sorted.length === 0) return {};
  const radius = Math.max(120, sorted.length * 30);
  type ForceNode = SimulationNodeDatum & { id: string };
  type ForceLink = SimulationLinkDatum<ForceNode> & { source: string; target: string };
  const nodes: ForceNode[] = sorted.map((node, index) => {
    const angle = (2 * Math.PI * index) / sorted.length;
    return {
      id: node.id,
      x: Math.cos(angle) * radius,
      y: Math.sin(angle) * radius,
    };
  });
  const links: ForceLink[] = graph.edges.map((edge) => ({
    source: edge.source,
    target: edge.target,
  }));
  const simulation = forceSimulation<ForceNode>(nodes)
    .force(
      "link",
      forceLink<ForceNode, ForceLink>(links)
        .id((node) => node.id)
        .distance(130)
        .strength(0.25),
    )
    .force("charge", forceManyBody<ForceNode>().strength(-320))
    .force("center", forceCenter<ForceNode>(0, 0))
    .force("x", forceX<ForceNode>(0).strength(0.05))
    .force("y", forceY<ForceNode>(0).strength(0.05))
    .force("collide", forceCollide<ForceNode>(86))
    .stop();
  for (let index = 0; index < 90; index += 1) simulation.tick();
  return Object.fromEntries(
    nodes.map((node) => [
      node.id,
      { x: Math.round(node.x ?? 0), y: Math.round(node.y ?? 0) },
    ]),
  );
}

/** 统计各状态节点数，供筛选栏显示数量。 */
export function countNodesByStatus(nodes: ProfileGraphNode[]): Record<"all" | ProfileNodeStatus, number> {
  const counts: Record<"all" | ProfileNodeStatus, number> = {
    all: nodes.length,
    mastered: 0,
    learning: 0,
    weak: 0,
  };
  for (const node of nodes) counts[node.status] += 1;
  return counts;
}
