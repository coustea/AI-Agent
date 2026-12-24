// learnerProfileGraph.ts 负责学习画像图的纯数据转换、筛选、确定性分层/分簇无重叠布局与关系描述。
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
  orbClass: string;
  badgeClass: string;
  dotClass: string;
  color: string;
}

export const PROFILE_STATUS_META: Record<ProfileNodeStatus, ProfileStatusMeta> = {
  mastered: {
    label: "已掌握",
    orbClass:
      "bg-[var(--success-soft)] text-[var(--success)] border-[var(--success)]/45",
    badgeClass: "bg-[var(--success-soft)] text-[var(--success)]",
    dotClass: "bg-[var(--success)]",
    color: "var(--success)",
  },
  learning: {
    label: "学习中",
    orbClass:
      "bg-[#EBF4F8] text-[#2E6B8A] border-[#2E6B8A]/40 dark:bg-[#1D2C38] dark:text-[#60A5FA] dark:border-[#60A5FA]/45",
    badgeClass:
      "bg-[#EBF4F8] text-[#2E6B8A] dark:bg-[#1D2C38] dark:text-[#60A5FA]",
    dotClass: "bg-[#2E6B8A] dark:bg-[#60A5FA]",
    color: "#2E6B8A",
  },
  weak: {
    label: "待加强",
    orbClass:
      "bg-[var(--warning-soft)] text-[var(--warning)] border-[var(--warning)]/50",
    badgeClass: "bg-[var(--warning-soft)] text-[var(--warning)]",
    dotClass: "bg-[var(--warning)]",
    color: "var(--warning)",
  },
};

export interface ProfileRelationMeta {
  label: string;
  color: string;
  dash?: string;
  directed: boolean;
  pillClass: string;
}

export const PROFILE_RELATION_META: Record<ProfileEdgeRelation, ProfileRelationMeta> = {
  prerequisite: {
    label: "前置知识",
    color: "var(--accent)",
    directed: true,
    pillClass: "bg-accent-soft text-accent ring-accent/20",
  },
  related: {
    label: "相关",
    color: "color-mix(in oklab, var(--muted-foreground) 72%, transparent)",
    dash: "6 4",
    directed: false,
    pillClass: "bg-secondary text-muted-foreground ring-foreground/10",
  },
  contrasts: {
    label: "易混淆",
    color: "var(--destructive)",
    dash: "2 4",
    directed: false,
    pillClass: "bg-destructive-subtle text-destructive ring-destructive/20",
  },
};

export const PROFILE_STATUS_FILTERS: { value: "all" | ProfileNodeStatus; label: string }[] = [
  { value: "all", label: "全部" },
  { value: "mastered", label: "已掌握" },
  { value: "learning", label: "学习中" },
  { value: "weak", label: "待加强" },
];

export const GRAPH_NODE_FOOTPRINT = {
  width: 176,
  height: 108,
} as const;

const MIN_PAIR_X = 196;
const MIN_PAIR_Y = 122;

export interface ProfileGraphFilter {
  status: "all" | ProfileNodeStatus;
  query: string;
  focusOnly: boolean;
}

export interface NodePosition {
  x: number;
  y: number;
}

export interface NodeNeighbor {
  key: string;
  nodeId: string;
  label: string;
  status: ProfileNodeStatus;
  relation: ProfileEdgeRelation;
  roleLabel: string;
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

/** 返回指定节点的可点击邻接主题信息，供右侧节点检查器跳转与高亮使用。 */
export function getNodeNeighbors(nodeId: string, graph: LearnerProfileGraph): NodeNeighbor[] {
  const nodeMap = new Map(graph.nodes.map((node) => [node.id, node]));
  const neighbors: NodeNeighbor[] = [];
  for (const edge of graph.edges) {
    if (edge.source !== nodeId && edge.target !== nodeId) continue;
    const otherId = edge.source === nodeId ? edge.target : edge.source;
    const other = nodeMap.get(otherId);
    if (!other) continue;
    let roleLabel: string;
    if (edge.relation === "prerequisite") {
      roleLabel = edge.target === nodeId ? "前置知识" : "后续主题";
    } else if (edge.relation === "related") {
      roleLabel = "相关";
    } else {
      roleLabel = "易混淆";
    }
    neighbors.push({
      key: edge.id,
      nodeId: other.id,
      label: other.label,
      status: other.status,
      relation: edge.relation,
      roleLabel,
    });
  }
  return neighbors;
}

/** 统计每个节点在图中的度数，供枢纽节点适度放大呈现。 */
export function computeNodeDegrees(graph: LearnerProfileGraph): Record<string, number> {
  const degrees: Record<string, number> = {};
  for (const node of graph.nodes) degrees[node.id] = 0;
  for (const edge of graph.edges) {
    if (edge.source in degrees) degrees[edge.source] += 1;
    if (edge.target in degrees) degrees[edge.target] += 1;
  }
  return degrees;
}

/** 将节点按无向连通分量分组，并按规模、关注数与最小 ID 确定性排序。 */
function partitionComponents(graph: LearnerProfileGraph): ProfileGraphNode[][] {
  const nodeMap = new Map(graph.nodes.map((node) => [node.id, node]));
  const adjacency = new Map<string, Set<string>>();
  for (const node of graph.nodes) adjacency.set(node.id, new Set());
  for (const edge of graph.edges) {
    if (!adjacency.has(edge.source) || !adjacency.has(edge.target)) continue;
    adjacency.get(edge.source)!.add(edge.target);
    adjacency.get(edge.target)!.add(edge.source);
  }

  const visited = new Set<string>();
  const components: ProfileGraphNode[][] = [];
  const sortedIds = [...nodeMap.keys()].sort((a, b) => a.localeCompare(b));

  for (const startId of sortedIds) {
    if (visited.has(startId)) continue;
    const queue = [startId];
    visited.add(startId);
    const compIds: string[] = [];
    while (queue.length > 0) {
      const current = queue.shift()!;
      compIds.push(current);
      const nextIds = [...(adjacency.get(current) ?? [])].sort((a, b) => a.localeCompare(b));
      for (const nextId of nextIds) {
        if (!visited.has(nextId)) {
          visited.add(nextId);
          queue.push(nextId);
        }
      }
    }
    compIds.sort((a, b) => a.localeCompare(b));
    components.push(compIds.map((id) => nodeMap.get(id)!));
  }

  components.sort((a, b) => {
    if (b.length !== a.length) return b.length - a.length;
    const focusA = a.filter((n) => n.is_current_focus).length;
    const focusB = b.filter((n) => n.is_current_focus).length;
    if (focusB !== focusA) return focusB - focusA;
    return a[0].id.localeCompare(b[0].id);
  });
  return components;
}

/** 计算前置关系拓扑层级（对环安全），让前置节点自然位于后续节点上方。 */
function computePrerequisiteDepths(
  compNodes: ProfileGraphNode[],
  prereqEdges: { source: string; target: string }[],
): { depths: Record<string, number>; hasPrereq: boolean } {
  const depths: Record<string, number> = {};
  for (const node of compNodes) depths[node.id] = 0;
  if (prereqEdges.length === 0) return { depths, hasPrereq: false };

  const inDegree = new Map<string, number>();
  const outgoing = new Map<string, string[]>();
  for (const node of compNodes) {
    inDegree.set(node.id, 0);
    outgoing.set(node.id, []);
  }
  for (const edge of prereqEdges) {
    if (edge.source === edge.target) continue;
    outgoing.get(edge.source)!.push(edge.target);
    inDegree.set(edge.target, (inDegree.get(edge.target) ?? 0) + 1);
  }

  // Kahn 拓扑推进求 DAG 最长前置深度，最多迭代节点数次确保含环图也能收敛。
  const queue = compNodes
    .map((n) => n.id)
    .filter((id) => (inDegree.get(id) ?? 0) === 0);
  const processed = new Set<string>();
  while (queue.length > 0) {
    const u = queue.shift()!;
    processed.add(u);
    for (const v of outgoing.get(u) ?? []) {
      depths[v] = Math.max(depths[v], depths[u] + 1);
      const nextIn = (inDegree.get(v) ?? 0) - 1;
      inDegree.set(v, nextIn);
      if (nextIn === 0) queue.push(v);
    }
  }

  // 对环内未进入队列的节点做有限轮松弛，避免层级信息丢失。
  if (processed.size < compNodes.length) {
    const maxDepth = compNodes.length - 1;
    for (let iter = 0; iter < compNodes.length; iter += 1) {
      let changed = false;
      for (const edge of prereqEdges) {
        if (edge.source === edge.target) continue;
        const candidate = Math.min(maxDepth, depths[edge.source] + 1);
        if (candidate > depths[edge.target]) {
          depths[edge.target] = candidate;
          changed = true;
        }
      }
      if (!changed) break;
    }
  }

  return { depths, hasPrereq: true };
}

/** 对分量内节点执行确定性矩形 AABB 排斥迭代，消除卡片与文字标签重叠。 */
function resolveOverlaps<T extends { id: string; x?: number; y?: number }>(
  nodes: T[],
  minX: number,
  minY: number,
): void {
  const maxIter = 80;
  for (let iter = 0; iter < maxIter; iter += 1) {
    let moved = false;
    for (let i = 0; i < nodes.length; i += 1) {
      for (let j = i + 1; j < nodes.length; j += 1) {
        const a = nodes[i];
        const b = nodes[j];
        const ax = a.x ?? 0;
        const ay = a.y ?? 0;
        const bx = b.x ?? 0;
        const by = b.y ?? 0;
        const dx = bx - ax;
        const dy = by - ay;
        const overlapX = minX - Math.abs(dx);
        const overlapY = minY - Math.abs(dy);
        if (overlapX > 0 && overlapY > 0) {
          moved = true;
          if (overlapX <= overlapY) {
            const sign = dx === 0 ? ((i + j) % 2 === 0 ? 1 : -1) : Math.sign(dx);
            const shift = overlapX / 2 + 0.5;
            a.x = ax - sign * shift;
            b.x = bx + sign * shift;
          } else {
            const sign = dy === 0 ? ((i + j) % 2 === 0 ? 1 : -1) : Math.sign(dy);
            const shift = overlapY / 2 + 0.5;
            a.y = ay - sign * shift;
            b.y = by + sign * shift;
          }
        }
      }
    }
    if (!moved) break;
  }
}

/** 以连通分量分层力导向 + 矩形去重叠 + 2D 货架拼排计算确定性布局，不向服务端写入坐标。 */
export function layoutLearnerProfileGraph(graph: LearnerProfileGraph): Record<string, NodePosition> {
  if (graph.nodes.length === 0) return {};
  if (graph.nodes.length === 1) {
    return { [graph.nodes[0].id]: { x: 0, y: 0 } };
  }

  const components = partitionComponents(graph);
  type ForceNode = SimulationNodeDatum & { id: string };
  type ForceLink = SimulationLinkDatum<ForceNode> & { source: string; target: string };

  interface PackedComponent {
    nodes: { id: string; x: number; y: number }[];
    width: number;
    height: number;
  }

  const packed: PackedComponent[] = [];

  for (const comp of components) {
    if (comp.length === 1) {
      packed.push({
        nodes: [{ id: comp[0].id, x: GRAPH_NODE_FOOTPRINT.width / 2, y: GRAPH_NODE_FOOTPRINT.height / 2 }],
        width: GRAPH_NODE_FOOTPRINT.width,
        height: GRAPH_NODE_FOOTPRINT.height,
      });
      continue;
    }

    const compIds = new Set(comp.map((n) => n.id));
    const compEdges = graph.edges.filter((e) => compIds.has(e.source) && compIds.has(e.target));
    const prereqEdges = compEdges.filter((e) => e.relation === "prerequisite");
    const { depths, hasPrereq } = computePrerequisiteDepths(comp, prereqEdges);
    const depthValues = Object.values(depths);
    const avgDepth = depthValues.reduce((sum, v) => sum + v, 0) / depthValues.length;

    const radius = Math.max(150, comp.length * 44);
    const nodes: ForceNode[] = comp.map((node, index) => {
      const angle = (2 * Math.PI * index) / comp.length;
      return {
        id: node.id,
        x: Math.cos(angle) * radius,
        y: hasPrereq
          ? (depths[node.id] - avgDepth) * 155 + Math.sin(angle) * 24
          : Math.sin(angle) * radius,
      };
    });

    const links: ForceLink[] = compEdges.map((edge) => ({
      source: edge.source,
      target: edge.target,
    }));

    const simulation = forceSimulation<ForceNode>(nodes)
      .force(
        "link",
        forceLink<ForceNode, ForceLink>(links)
          .id((node) => node.id)
          .distance(220)
          .strength(0.35),
      )
      .force("charge", forceManyBody<ForceNode>().strength(-560))
      .force("center", forceCenter<ForceNode>(0, 0))
      .force("x", forceX<ForceNode>(0).strength(0.04))
      .force(
        "y",
        hasPrereq
          ? forceY<ForceNode>((node) => (depths[node.id] - avgDepth) * 155).strength(0.34)
          : forceY<ForceNode>(0).strength(0.05),
      )
      .force("collide", forceCollide<ForceNode>(110))
      .stop();

    for (let tick = 0; tick < 140; tick += 1) simulation.tick();

    // 在去重叠时保持前置层级方向：若前置节点在 y 上反超后续节点，先轻柔交换 y 方向偏置再消碰。
    if (hasPrereq) {
      for (const node of nodes) {
        const targetY = (depths[node.id] - avgDepth) * 155;
        node.y = (node.y ?? 0) * 0.65 + targetY * 0.35;
      }
    }

    resolveOverlaps(nodes, MIN_PAIR_X, MIN_PAIR_Y);

    const halfW = GRAPH_NODE_FOOTPRINT.width / 2;
    const halfH = GRAPH_NODE_FOOTPRINT.height / 2;
    let minX = Infinity;
    let maxX = -Infinity;
    let minY = Infinity;
    let maxY = -Infinity;
    for (const node of nodes) {
      const x = node.x ?? 0;
      const y = node.y ?? 0;
      if (x - halfW < minX) minX = x - halfW;
      if (x + halfW > maxX) maxX = x + halfW;
      if (y - halfH < minY) minY = y - halfH;
      if (y + halfH > maxY) maxY = y + halfH;
    }

    packed.push({
      nodes: nodes.map((node) => ({
        id: node.id,
        x: (node.x ?? 0) - minX,
        y: (node.y ?? 0) - minY,
      })),
      width: maxX - minX,
      height: maxY - minY,
    });
  }

  // 2D 货架拼排各连通分量，控制整体宽高比平衡。
  const gapX = 96;
  const gapY = 92;
  const totalArea = packed.reduce(
    (sum, comp) => sum + (comp.width + gapX) * (comp.height + gapY),
    0,
  );
  const targetRowWidth = Math.max(580, Math.sqrt(totalArea) * 1.45);

  const placed: { id: string; x: number; y: number }[] = [];
  let cursorX = 0;
  let cursorY = 0;
  let rowHeight = 0;

  for (const comp of packed) {
    if (cursorX > 0 && cursorX + comp.width > targetRowWidth) {
      cursorX = 0;
      cursorY += rowHeight + gapY;
      rowHeight = 0;
    }
    const offsetY = cursorY;
    for (const node of comp.nodes) {
      placed.push({
        id: node.id,
        x: node.x + cursorX,
        y: node.y + offsetY,
      });
    }
    cursorX += comp.width + gapX;
    if (comp.height > rowHeight) rowHeight = comp.height;
  }

  // 将所有节点坐标平移至整体包围盒中心 (0, 0) 并四舍五入为整数。
  let globalMinX = Infinity;
  let globalMaxX = -Infinity;
  let globalMinY = Infinity;
  let globalMaxY = -Infinity;
  for (const node of placed) {
    if (node.x < globalMinX) globalMinX = node.x;
    if (node.x > globalMaxX) globalMaxX = node.x;
    if (node.y < globalMinY) globalMinY = node.y;
    if (node.y > globalMaxY) globalMaxY = node.y;
  }
  const centerX = (globalMinX + globalMaxX) / 2;
  const centerY = (globalMinY + globalMaxY) / 2;

  return Object.fromEntries(
    placed.map((node) => [
      node.id,
      {
        x: Math.round(node.x - centerX),
        y: Math.round(node.y - centerY),
      },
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
