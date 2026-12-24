// LearnerProfileGraph.tsx 使用 React Flow 渲染星图圆球风格学习画像知识图谱，支持曲边、1-hop 聚光高亮与浮动控件。
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Background,
  BackgroundVariant,
  BaseEdge,
  EdgeLabelRenderer,
  Handle,
  MarkerType,
  MiniMap,
  Panel,
  Position,
  ReactFlow,
  useEdgesState,
  useInternalNode,
  useNodesState,
  useReactFlow,
  type Edge,
  type EdgeProps,
  type Node,
  type NodeProps,
  type ReactFlowInstance,
} from "@xyflow/react";
import "@xyflow/react/dist/style.css";
import { AlertCircle, Check, Compass, Maximize2, Minus, Plus } from "lucide-react";

import { useTheme } from "@/hooks/useTheme";
import {
  PROFILE_RELATION_META,
  PROFILE_STATUS_META,
  computeNodeDegrees,
  layoutLearnerProfileGraph,
  type NodePosition,
} from "@/lib/learnerProfileGraph";
import { cn } from "@/lib/utils";
import type {
  LearnerProfileGraph as ProfileGraph,
  ProfileEdgeRelation,
  ProfileNodeStatus,
} from "@/types/api";

const NODE_WIDTH = 164;
const ORB_SLOT_SIZE = 52;
const ORB_CENTER_X = NODE_WIDTH / 2;
const ORB_CENTER_Y = ORB_SLOT_SIZE / 2;

const HANDLE_STYLE = {
  opacity: 0,
  width: 1,
  height: 1,
  minWidth: 1,
  minHeight: 1,
  border: 0,
  background: "transparent",
  pointerEvents: "none",
  left: ORB_CENTER_X,
  top: ORB_CENTER_Y,
  transform: "translate(-50%, -50%)",
} as const;

interface ProfileNodeData extends Record<string, unknown> {
  id: string;
  label: string;
  status: ProfileNodeStatus;
  isCurrentFocus: boolean;
  isLargeOrb: boolean;
  isHighlighted: boolean;
  isDimmed: boolean;
  note: string;
  onSelect: (id: string) => void;
}

interface ProfileEdgeData extends Record<string, unknown> {
  relation: ProfileEdgeRelation;
  sourceIsFocus: boolean;
  targetIsFocus: boolean;
  sourceRadius: number;
  targetRadius: number;
  isHighlighted: boolean;
  isDimmed: boolean;
  showLabel: boolean;
}

type ProfileFlowNode = Node<ProfileNodeData, "profile">;
type ProfileFlowEdge = Edge<ProfileEdgeData, "profileEdge">;

function StatusIcon({ status, className }: { status: ProfileNodeStatus; className?: string }) {
  if (status === "mastered") return <Check className={className} strokeWidth={2.2} aria-hidden="true" />;
  if (status === "weak") return <AlertCircle className={className} strokeWidth={2} aria-hidden="true" />;
  return <Compass className={className} strokeWidth={1.9} aria-hidden="true" />;
}

/** 星图圆球节点：状态由颜色、图标与图例共同编码，当前关注节点呈现赤陶虚线光环与微标。 */
function ProfileNode({ data, selected }: NodeProps<ProfileFlowNode>) {
  const meta = PROFILE_STATUS_META[data.status];
  const orbSizeClass = data.isLargeOrb ? "size-12" : "size-10";
  const iconSizeClass = data.isLargeOrb ? "size-[18px]" : "size-4";

  return (
    <div
      className={cn(
        "group relative flex w-[164px] select-none flex-col items-center transition-opacity duration-200",
        data.isDimmed ? "opacity-25" : "opacity-100",
      )}
    >
      <Handle type="target" id="target" position={Position.Top} style={HANDLE_STYLE} />
      <button
        type="button"
        onClick={(event) => {
          event.stopPropagation();
          data.onSelect(data.id);
        }}
        className="nodrag flex w-full cursor-pointer flex-col items-center rounded-xl text-center focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/70 focus-visible:ring-offset-2 focus-visible:ring-offset-background"
        aria-label={`${data.label}，${meta.label}${data.isCurrentFocus ? "，当前关注" : ""}`}
        aria-pressed={Boolean(selected)}
      >
        <div className="relative flex h-[52px] w-[52px] items-center justify-center">
          {data.isCurrentFocus && (
            <span
              className="pointer-events-none absolute -inset-0.5 rounded-full border border-dashed border-primary/55 shadow-[0_0_16px_-2px_color-mix(in_oklab,var(--primary)_28%,transparent)]"
              aria-hidden="true"
            />
          )}
          <span
            className={cn(
              "relative flex items-center justify-center rounded-full border-[1.5px] shadow-card transition-all duration-200",
              orbSizeClass,
              meta.orbClass,
              "group-hover:scale-[1.06] group-hover:shadow-floating",
              data.isHighlighted && "shadow-floating",
              selected && "scale-[1.07] ring-2 ring-foreground/60 ring-offset-2 ring-offset-background",
            )}
          >
            <StatusIcon status={data.status} className={iconSizeClass} />
            {data.isCurrentFocus && (
              <span
                className="profile-focus-pulse absolute -top-0.5 -right-0.5 size-2.5 rounded-full bg-primary ring-2 ring-background"
                aria-hidden="true"
              />
            )}
          </span>
        </div>

        <span
          className={cn(
            "mt-2 max-w-[160px] rounded-md bg-background/85 px-2 py-0.5 text-center text-[12px] font-medium leading-snug text-foreground backdrop-blur-[2px] [text-wrap:balance]",
            selected && "bg-card/95 shadow-control ring-1 ring-foreground/[0.08]",
          )}
        >
          {data.label}
        </span>

        {data.isCurrentFocus && (
          <span className="mt-1 inline-flex items-center gap-1 rounded-full bg-accent-soft/95 px-1.5 py-px text-[9.5px] font-medium text-accent ring-1 ring-accent/20">
            <span className="size-1.5 rounded-full bg-primary" aria-hidden="true" />
            当前关注
          </span>
        )}
      </button>
      <Handle type="source" id="source" position={Position.Top} style={HANDLE_STYLE} />
    </div>
  );
}

/** 曲边关系线：按实时圆球外缘裁剪起止点，避免箭头被节点遮挡；聚光态展示关系药丸标签。 */
function ProfileEdge({
  id,
  source,
  target,
  markerEnd,
  data,
}: EdgeProps<ProfileFlowEdge>) {
  const sourceNode = useInternalNode(source);
  const targetNode = useInternalNode(target);

  if (!sourceNode || !targetNode || !data) return null;

  const meta = PROFILE_RELATION_META[data.relation];
  const scx = sourceNode.internals.positionAbsolute.x + ORB_CENTER_X;
  const scy = sourceNode.internals.positionAbsolute.y + ORB_CENTER_Y;
  const tcx = targetNode.internals.positionAbsolute.x + ORB_CENTER_X;
  const tcy = targetNode.internals.positionAbsolute.y + ORB_CENTER_Y;

  const dx = tcx - scx;
  const dy = tcy - scy;
  const dist = Math.hypot(dx, dy);
  if (dist < 1) return null;

  const ux = dx / dist;
  const uy = dy / dist;
  const px = -uy;
  const py = ux;

  const curveSign = source.localeCompare(target) <= 0 ? 1 : -1;
  const curveOffset = Math.min(30, Math.max(12, dist * 0.11)) * curveSign;
  const mx = (scx + tcx) / 2 + px * curveOffset;
  const my = (scy + tcy) / 2 + py * curveOffset;

  const sLen = Math.hypot(mx - scx, my - scy) || 1;
  const tLen = Math.hypot(mx - tcx, my - tcy) || 1;
  const startPad = data.sourceRadius + (data.sourceIsFocus ? 9 : 6);
  const endPad = data.targetRadius + (meta.directed ? 11 : data.targetIsFocus ? 9 : 6);

  const sx = scx + ((mx - scx) / sLen) * startPad;
  const sy = scy + ((my - scy) / sLen) * startPad;
  const tx = tcx + ((mx - tcx) / tLen) * endPad;
  const ty = tcy + ((my - tcy) / tLen) * endPad;

  const path = `M ${sx} ${sy} Q ${mx} ${my} ${tx} ${ty}`;
  const labelX = 0.25 * sx + 0.5 * mx + 0.25 * tx;
  const labelY = 0.25 * sy + 0.5 * my + 0.25 * ty;

  const baseWidth =
    data.relation === "prerequisite" ? 1.75 : data.relation === "contrasts" ? 1.6 : 1.4;
  const strokeWidth = data.isHighlighted ? baseWidth + 0.6 : baseWidth;
  const opacity = data.isDimmed ? 0.14 : 1;

  return (
    <g style={{ opacity, transition: "opacity 200ms ease" }}>
      <BaseEdge
        id={id}
        path={path}
        markerEnd={meta.directed ? markerEnd : undefined}
        interactionWidth={18}
        style={{
          stroke: meta.color,
          strokeWidth,
          strokeDasharray: meta.dash,
          strokeLinecap: meta.dash ? "round" : "butt",
        }}
      />
      {data.relation === "contrasts" && (
        <>
          <circle cx={sx} cy={sy} r={3} fill={meta.color} />
          <circle cx={tx} cy={ty} r={3} fill={meta.color} />
        </>
      )}
      {data.showLabel && (
        <EdgeLabelRenderer>
          <div
            className={cn(
              "nodrag nopan pointer-events-none rounded-full px-2 py-0.5 text-[10px] font-medium shadow-control ring-1 backdrop-blur-[2px]",
              meta.pillClass,
            )}
            style={{
              position: "absolute",
              transform: `translate(-50%, -50%) translate(${labelX}px, ${labelY}px)`,
              zIndex: 5,
            }}
          >
            {meta.label}
          </div>
        </EdgeLabelRenderer>
      )}
    </g>
  );
}

const NODE_TYPES = { profile: ProfileNode };
const EDGE_TYPES = { profileEdge: ProfileEdge };

/** 画布右下角浮动缩放与自适应工具条。 */
function GraphToolbar() {
  const { zoomIn, zoomOut, fitView } = useReactFlow();
  const btnClass =
    "flex size-7 items-center justify-center rounded-lg text-muted-foreground transition-colors hover:bg-secondary hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/70";
  return (
    <Panel position="bottom-right" className="m-3">
      <div className="flex items-center gap-0.5 rounded-xl bg-card/90 p-1 shadow-control ring-1 ring-foreground/[0.06] backdrop-blur-md dark:ring-white/[0.08]">
        <button
          type="button"
          onClick={() => void zoomIn({ duration: 180 })}
          className={btnClass}
          aria-label="放大"
          title="放大"
        >
          <Plus className="size-3.5" aria-hidden="true" />
        </button>
        <button
          type="button"
          onClick={() => void zoomOut({ duration: 180 })}
          className={btnClass}
          aria-label="缩小"
          title="缩小"
        >
          <Minus className="size-3.5" aria-hidden="true" />
        </button>
        <span className="mx-0.5 h-3.5 w-px bg-border" aria-hidden="true" />
        <button
          type="button"
          onClick={() => void fitView({ padding: 0.24, maxZoom: 1.08, duration: 240 })}
          className={btnClass}
          aria-label="适应画布"
          title="适应画布"
        >
          <Maximize2 className="size-3.5" aria-hidden="true" />
        </button>
      </div>
    </Panel>
  );
}

/** 画布左下角统一图例：同时编码节点状态圆点与连线关系语义。 */
function GraphLegend() {
  return (
    <Panel position="bottom-left" className="m-3 hidden sm:block">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 rounded-xl bg-card/90 px-3 py-1.5 text-[10.5px] text-muted-foreground shadow-control ring-1 ring-foreground/[0.06] backdrop-blur-md dark:ring-white/[0.08]">
        {(["mastered", "learning", "weak"] as ProfileNodeStatus[]).map((status) => (
          <span key={status} className="inline-flex items-center gap-1.5">
            <span
              className={cn("size-2 rounded-full", PROFILE_STATUS_META[status].dotClass)}
              aria-hidden="true"
            />
            {PROFILE_STATUS_META[status].label}
          </span>
        ))}
        <span className="h-3 w-px bg-border" aria-hidden="true" />
        {(["prerequisite", "related", "contrasts"] as ProfileEdgeRelation[]).map((relation) => {
          const meta = PROFILE_RELATION_META[relation];
          return (
            <span key={relation} className="inline-flex items-center gap-1.5">
              <svg width="20" height="8" viewBox="0 0 20 8" className="shrink-0" aria-hidden="true">
                <line
                  x1="1"
                  y1="4"
                  x2={meta.directed ? "14" : "19"}
                  y2="4"
                  stroke={meta.color}
                  strokeWidth="1.6"
                  strokeDasharray={meta.dash}
                  strokeLinecap={meta.dash ? "round" : "butt"}
                />
                {meta.directed && (
                  <polygon points="14,1.2 19.5,4 14,6.8" fill={meta.color} />
                )}
                {relation === "contrasts" && (
                  <>
                    <circle cx="2" cy="4" r="1.8" fill={meta.color} />
                    <circle cx="18" cy="4" r="1.8" fill={meta.color} />
                  </>
                )}
              </svg>
              {meta.label}
            </span>
          );
        })}
      </div>
    </Panel>
  );
}

function buildFlowNodes(
  graph: ProfileGraph,
  layout: Record<string, NodePosition>,
  degrees: Record<string, number>,
  selectedNodeId: string | null,
  onSelect: (id: string) => void,
): ProfileFlowNode[] {
  return graph.nodes.map((node) => ({
    id: node.id,
    type: "profile" as const,
    position: layout[node.id] ?? { x: 0, y: 0 },
    selected: node.id === selectedNodeId,
    data: {
      id: node.id,
      label: node.label,
      status: node.status,
      isCurrentFocus: node.is_current_focus,
      isLargeOrb: node.is_current_focus || (degrees[node.id] ?? 0) >= 2,
      isHighlighted: false,
      isDimmed: false,
      note: node.note,
      onSelect,
    },
    draggable: true,
    selectable: true,
  }));
}

function buildFlowEdges(
  graph: ProfileGraph,
  degrees: Record<string, number>,
): ProfileFlowEdge[] {
  const nodeMap = new Map(graph.nodes.map((n) => [n.id, n]));
  return graph.edges.map((edge) => {
    const meta = PROFILE_RELATION_META[edge.relation];
    const sourceNode = nodeMap.get(edge.source);
    const targetNode = nodeMap.get(edge.target);
    const sourceIsFocus = Boolean(sourceNode?.is_current_focus);
    const targetIsFocus = Boolean(targetNode?.is_current_focus);
    const sourceRadius = sourceIsFocus || (degrees[edge.source] ?? 0) >= 2 ? 24 : 20;
    const targetRadius = targetIsFocus || (degrees[edge.target] ?? 0) >= 2 ? 24 : 20;
    return {
      id: edge.id,
      source: edge.source,
      target: edge.target,
      sourceHandle: "source",
      targetHandle: "target",
      type: "profileEdge" as const,
      markerEnd: meta.directed
        ? {
            type: MarkerType.ArrowClosed,
            color: meta.color,
            width: 14,
            height: 14,
          }
        : undefined,
      data: {
        relation: edge.relation,
        sourceIsFocus,
        targetIsFocus,
        sourceRadius,
        targetRadius,
        isHighlighted: false,
        isDimmed: false,
        showLabel: false,
      },
      selectable: false,
      focusable: false,
    };
  });
}

interface ProfileGraphCanvasProps {
  graph: ProfileGraph;
  selectedNodeId: string | null;
  onSelectNode: (nodeId: string | null) => void;
}

/** 画布内部组件：仅在图谱结构变化时重建，悬停与选中通过状态同步保持拖拽位置不丢失。 */
function ProfileGraphCanvas({ graph, selectedNodeId, onSelectNode }: ProfileGraphCanvasProps) {
  const { isDark } = useTheme();
  const [hoveredNodeId, setHoveredNodeId] = useState<string | null>(null);
  const instanceRef = useRef<ReactFlowInstance<ProfileFlowNode, ProfileFlowEdge> | null>(null);

  const selectHandler = useCallback((nodeId: string) => onSelectNode(nodeId), [onSelectNode]);
  const degrees = useMemo(() => computeNodeDegrees(graph), [graph]);
  const layout = useMemo(() => layoutLearnerProfileGraph(graph), [graph]);
  const initialNodes = useMemo(
    () => buildFlowNodes(graph, layout, degrees, selectedNodeId, selectHandler),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [graph, layout, degrees, selectHandler],
  );
  const initialEdges = useMemo(() => buildFlowEdges(graph, degrees), [graph, degrees]);

  const [nodes, setNodes, onNodesChange] = useNodesState<ProfileFlowNode>(initialNodes);
  const [edges, setEdges, onEdgesChange] = useEdgesState<ProfileFlowEdge>(initialEdges);

  const activeNodeId = hoveredNodeId ?? selectedNodeId;
  const spotlight = useMemo(() => {
    if (!activeNodeId || !graph.nodes.some((n) => n.id === activeNodeId)) {
      return { active: false, nodeIds: new Set<string>(), edgeIds: new Set<string>() };
    }
    const nodeIds = new Set<string>([activeNodeId]);
    const edgeIds = new Set<string>();
    for (const edge of graph.edges) {
      if (edge.source === activeNodeId || edge.target === activeNodeId) {
        edgeIds.add(edge.id);
        nodeIds.add(edge.source);
        nodeIds.add(edge.target);
      }
    }
    return { active: true, nodeIds, edgeIds };
  }, [activeNodeId, graph]);

  useEffect(() => {
    setNodes((prev) =>
      prev.map((node) => {
        const isHighlighted = spotlight.active && spotlight.nodeIds.has(node.id);
        const isDimmed = spotlight.active && !spotlight.nodeIds.has(node.id);
        const nextSelected = node.id === selectedNodeId;
        if (
          node.selected === nextSelected &&
          node.data.isHighlighted === isHighlighted &&
          node.data.isDimmed === isDimmed
        ) {
          return node;
        }
        return {
          ...node,
          selected: nextSelected,
          data: {
            ...node.data,
            isHighlighted,
            isDimmed,
          },
        };
      }),
    );
    setEdges((prev) =>
      prev.map((edge) => {
        const isHighlighted = spotlight.active && spotlight.edgeIds.has(edge.id);
        const isDimmed = spotlight.active && !spotlight.edgeIds.has(edge.id);
        const showLabel = isHighlighted;
        if (
          edge.data?.isHighlighted === isHighlighted &&
          edge.data?.isDimmed === isDimmed &&
          edge.data?.showLabel === showLabel
        ) {
          return edge;
        }
        return {
          ...edge,
          data: edge.data
            ? {
                ...edge.data,
                isHighlighted,
                isDimmed,
                showLabel,
              }
            : edge.data,
        };
      }),
    );
  }, [selectedNodeId, setEdges, setNodes, spotlight]);

  useEffect(() => {
    const instance = instanceRef.current;
    if (!instance || !selectedNodeId) return;
    const target = instance.getNode(selectedNodeId);
    if (!target) return;
    const currentZoom = instance.getZoom();
    void instance.setCenter(
      target.position.x + ORB_CENTER_X,
      target.position.y + 42,
      { zoom: Math.max(currentZoom, 0.95), duration: 280 },
    );
  }, [selectedNodeId]);

  const minimapColor = useCallback((node: Node) => {
    const status = (node.data as ProfileNodeData | undefined)?.status;
    if (status === "mastered") return "#2C7A4B";
    if (status === "learning") return "#2E6B8A";
    return "#A35B14";
  }, []);

  const handleInit = useCallback(
    (instance: ReactFlowInstance<ProfileFlowNode, ProfileFlowEdge>) => {
      instanceRef.current = instance;
      requestAnimationFrame(() => {
        void instance.fitView({ padding: 0.24, maxZoom: 1.08 });
      });
    },
    [],
  );

  return (
    <div
      data-theme={isDark ? "dark" : "light"}
      className="profile-graph relative h-full min-h-[340px] w-full overflow-hidden rounded-2xl bg-[radial-gradient(circle_at_50%_40%,var(--card)_0%,var(--sidebar)_100%)] ring-1 ring-foreground/[0.06] dark:ring-white/[0.08]"
    >
      <ReactFlow<ProfileFlowNode, ProfileFlowEdge>
        className={isDark ? "dark" : "light"}
        proOptions={{ hideAttribution: true }}
        nodes={nodes}
        edges={edges}
        nodeTypes={NODE_TYPES}
        edgeTypes={EDGE_TYPES}
        onNodesChange={onNodesChange}
        onEdgesChange={onEdgesChange}
        onNodeClick={(_, node) => selectHandler(node.id)}
        onNodeMouseEnter={(_, node) => setHoveredNodeId(node.id)}
        onNodeMouseLeave={() => setHoveredNodeId(null)}
        onPaneClick={() => onSelectNode(null)}
        onInit={handleInit}
        nodesConnectable={false}
        elementsSelectable
        minZoom={0.35}
        maxZoom={1.8}
        style={{ background: "transparent" }}
      >
        <Background
          variant={BackgroundVariant.Dots}
          gap={22}
          size={1}
          bgColor="transparent"
          color="color-mix(in oklab, var(--foreground) 10%, transparent)"
        />
        <GraphLegend />
        <GraphToolbar />
        {graph.nodes.length > 10 && (
          <MiniMap
            className="hidden !rounded-xl !border-0 !shadow-control ring-1 ring-foreground/[0.06] sm:block"
            pannable
            zoomable
            position="top-right"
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
  selectedNodeId: string | null;
  onSelectNode: (nodeId: string | null) => void;
}

/** 渲染只读学习画像图；图谱内容变化时重建画布并重新适应节点范围。 */
export function LearnerProfileGraph({
  graph,
  selectedNodeId,
  onSelectNode,
}: LearnerProfileGraphProps) {
  const graphKey = useMemo(() => JSON.stringify(graph), [graph]);
  return (
    <ProfileGraphCanvas
      key={graphKey}
      graph={graph}
      selectedNodeId={selectedNodeId}
      onSelectNode={onSelectNode}
    />
  );
}
