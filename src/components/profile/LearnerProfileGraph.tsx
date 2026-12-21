// LearnerProfileGraph.tsx 使用 React Flow 渲染学习画像知识图谱，布局由 d3-force 在本地计算。
import { useCallback, useMemo } from "react";
import {
  Background,
  Controls,
  Handle,
  MarkerType,
  MiniMap,
  Position,
  ReactFlow,
  useEdgesState,
  useNodesState,
  type Edge,
  type Node,
  type NodeProps,
  type ReactFlowInstance,
} from "@xyflow/react";
import "@xyflow/react/dist/style.css";

import { useTheme } from "@/hooks/useTheme";
import {
  PROFILE_RELATION_META,
  PROFILE_STATUS_META,
  layoutLearnerProfileGraph,
  type NodePosition,
} from "@/lib/learnerProfileGraph";
import { cn } from "@/lib/utils";
import type { LearnerProfileGraph as ProfileGraph, ProfileNodeStatus } from "@/types/api";

interface ProfileNodeData extends Record<string, unknown> {
  id: string;
  label: string;
  status: ProfileNodeStatus;
  isCurrentFocus: boolean;
  note: string;
  onSelect: (id: string) => void;
}

type ProfileFlowNode = Node<ProfileNodeData, "profile">;

type HandleSide = "left" | "right" | "top" | "bottom";

const HANDLE_POSITIONS: Record<HandleSide, Position> = {
  left: Position.Left,
  right: Position.Right,
  top: Position.Top,
  bottom: Position.Bottom,
};

const HANDLE_STYLE = {
  opacity: 0,
  width: 1,
  height: 1,
  minWidth: 1,
  minHeight: 1,
  border: 0,
  background: "transparent",
  pointerEvents: "none",
} as const;

const NODE_TYPES = { profile: ProfileNode };

/** 自定义知识点节点：状态使用颜色与文本双编码，当前关注节点额外显示描边与标签。 */
function ProfileNode({ data, selected }: NodeProps<ProfileFlowNode>) {
  const meta = PROFILE_STATUS_META[data.status];
  return (
    <div
      className={cn(
        "relative flex min-w-[132px] max-w-[210px] items-center gap-2 rounded-xl bg-card px-3 py-2 text-left shadow-control ring-1 transition-shadow",
        meta.nodeClass,
        data.isCurrentFocus && "ring-2 ring-accent/55 ring-offset-2 ring-offset-card",
        selected && "shadow-card ring-2 ring-foreground/40",
      )}
    >
      <Handle type="target" id="target-left" position={HANDLE_POSITIONS.left} style={HANDLE_STYLE} />
      <Handle type="target" id="target-right" position={HANDLE_POSITIONS.right} style={HANDLE_STYLE} />
      <Handle type="target" id="target-top" position={HANDLE_POSITIONS.top} style={HANDLE_STYLE} />
      <Handle type="target" id="target-bottom" position={HANDLE_POSITIONS.bottom} style={HANDLE_STYLE} />
      <button
        type="button"
        onClick={() => data.onSelect(data.id)}
        className="nodrag flex min-w-0 flex-1 items-start gap-2 text-left"
        aria-label={`${data.label}，${meta.label}${data.isCurrentFocus ? "，当前关注" : ""}`}
      >
        <span className={cn("mt-1 size-2 shrink-0 rounded-full", meta.dotClass)} aria-hidden="true" />
        <span className="min-w-0 flex-1">
          <span className="block break-words text-[12px] font-medium leading-snug text-foreground">
            {data.label}
          </span>
          <span className="mt-1 flex flex-wrap items-center gap-1 text-[10px]">
            <span
              className={cn(
                "inline-flex items-center rounded-full px-1.5 py-px font-medium",
                meta.badgeClass,
              )}
            >
              {meta.label}
            </span>
            {data.isCurrentFocus && (
              <span className="rounded-full bg-accent-soft px-1.5 py-px font-medium text-accent">
                当前关注
              </span>
            )}
          </span>
        </span>
      </button>
      <Handle type="source" id="source-left" position={HANDLE_POSITIONS.left} style={HANDLE_STYLE} />
      <Handle type="source" id="source-right" position={HANDLE_POSITIONS.right} style={HANDLE_STYLE} />
      <Handle type="source" id="source-top" position={HANDLE_POSITIONS.top} style={HANDLE_STYLE} />
      <Handle type="source" id="source-bottom" position={HANDLE_POSITIONS.bottom} style={HANDLE_STYLE} />
    </div>
  );
}

/** 将画像图转换为 React Flow 节点，节点位置来自本地确定性布局。 */
function buildFlowNodes(
  graph: ProfileGraph,
  layout: Record<string, NodePosition>,
  onSelect: (id: string) => void,
): ProfileFlowNode[] {
  return graph.nodes.map((node) => ({
    id: node.id,
    type: "profile" as const,
    position: layout[node.id] ?? { x: 0, y: 0 },
    data: {
      id: node.id,
      label: node.label,
      status: node.status,
      isCurrentFocus: node.is_current_focus,
      note: node.note,
      onSelect,
    },
    draggable: true,
    selectable: true,
  }));
}

/** 根据两节点的相对位置选择锚点边，让箭头停在节点边框外侧并保持可见。 */
function pickHandleSides(source: NodePosition, target: NodePosition): [HandleSide, HandleSide] {
  const dx = target.x - source.x;
  const dy = target.y - source.y;
  if (Math.abs(dx) >= Math.abs(dy)) {
    return dx >= 0 ? ["right", "left"] : ["left", "right"];
  }
  return dy >= 0 ? ["bottom", "top"] : ["top", "bottom"];
}

/** 将画像关系转换为 React Flow 边，用线型、颜色与箭头共同区分关系语义。 */
function buildFlowEdges(
  graph: ProfileGraph,
  layout: Record<string, NodePosition>,
): Edge[] {
  return graph.edges.map((edge) => {
    const meta = PROFILE_RELATION_META[edge.relation];
    const sides = pickHandleSides(
      layout[edge.source] ?? { x: 0, y: 0 },
      layout[edge.target] ?? { x: 0, y: 0 },
    );
    return {
      id: edge.id,
      source: edge.source,
      target: edge.target,
      sourceHandle: `source-${sides[0]}`,
      targetHandle: `target-${sides[1]}`,
      type: "straight",
      style: {
        stroke: meta.color,
        strokeWidth: 1.6,
        strokeDasharray: meta.dash,
      },
      markerEnd: {
        type: MarkerType.ArrowClosed,
        color: meta.color,
        width: 16,
        height: 16,
      },
      interactionWidth: 18,
      selectable: false,
      focusable: false,
    };
  });
}

interface ProfileGraphCanvasProps {
  graph: ProfileGraph;
  onSelectNode: (nodeId: string | null) => void;
}

/** 画布内部组件：挂载时已持有完整节点，确保 fitView 能按真实节点范围定位。 */
function ProfileGraphCanvas({ graph, onSelectNode }: ProfileGraphCanvasProps) {
  const { isDark } = useTheme();
  const selectHandler = useCallback((nodeId: string) => onSelectNode(nodeId), [onSelectNode]);
  const layout = useMemo(() => layoutLearnerProfileGraph(graph), [graph]);
  const initialNodes = useMemo(
    () => buildFlowNodes(graph, layout, selectHandler),
    [graph, layout, selectHandler],
  );
  const initialEdges = useMemo(() => buildFlowEdges(graph, layout), [graph, layout]);
  const [nodes, , onNodesChange] = useNodesState<ProfileFlowNode>(initialNodes);
  const [edges, , onEdgesChange] = useEdgesState<Edge>(initialEdges);

  const minimapColor = useCallback((node: Node) => {
    const status = (node.data as ProfileNodeData | undefined)?.status;
    if (status === "mastered") return "#10b981";
    if (status === "learning") return "#0ea5e9";
    return "#f59e0b";
  }, []);

  const handleInit = useCallback(
    (instance: ReactFlowInstance<ProfileFlowNode, Edge>) => {
      // 等节点尺寸完成测量后再适应画布，避免单节点筛选时按零尺寸居中导致节点偏移。
      requestAnimationFrame(() => {
        void instance.fitView({ padding: 0.28, maxZoom: 1.15 });
      });
    },
    [],
  );

  return (
    <div
      data-theme={isDark ? "dark" : "light"}
      className="profile-graph relative h-full min-h-[320px] w-full overflow-hidden rounded-2xl bg-sidebar/60 ring-1 ring-foreground/[0.05] dark:ring-white/[0.07]"
    >
      <ReactFlow<ProfileFlowNode, Edge>
        className={isDark ? "dark" : "light"}
        proOptions={{ hideAttribution: true }}
        nodes={nodes}
        edges={edges}
        nodeTypes={NODE_TYPES}
        onNodesChange={onNodesChange}
        onEdgesChange={onEdgesChange}
        onNodeClick={(_, node) => selectHandler(node.id)}
        onPaneClick={() => onSelectNode(null)}
        onInit={handleInit}
        nodesConnectable={false}
        elementsSelectable
        minZoom={0.35}
        maxZoom={1.8}
        style={{ background: "transparent" }}
      >
        <Background
          gap={24}
          size={1}
          bgColor="transparent"
          color="color-mix(in oklab, var(--foreground) 14%, transparent)"
        />
        <Controls showInteractive={false} />
        {graph.nodes.length > 8 && (
          <MiniMap
            className="hidden !rounded-xl !border-0 !shadow-control sm:block"
            pannable
            zoomable
            bgColor="var(--card)"
            nodeColor={minimapColor}
            nodeStrokeWidth={2}
            maskColor="color-mix(in srgb, var(--sidebar) 76%, transparent)"
          />
        )}
      </ReactFlow>
    </div>
  );
}

interface LearnerProfileGraphProps {
  graph: ProfileGraph;
  onSelectNode: (nodeId: string | null) => void;
}

/** 渲染只读学习画像图；图谱内容变化时重建画布并重新适应节点范围。 */
export function LearnerProfileGraph({ graph, onSelectNode }: LearnerProfileGraphProps) {
  const graphKey = useMemo(() => JSON.stringify(graph), [graph]);
  return (
    <ProfileGraphCanvas
      key={graphKey}
      graph={graph}
      onSelectNode={onSelectNode}
    />
  );
}
