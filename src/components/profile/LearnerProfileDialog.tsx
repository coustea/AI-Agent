// LearnerProfileDialog.tsx 基于 TanStack Query 展示自动生成的只读学习画像摘要、星图知识图谱与上下文节点检查器。
import { useEffect, useMemo, useState, type ReactNode } from "react";
import { useQuery } from "@tanstack/react-query";
import {
  AlertCircle,
  ArrowLeft,
  Brain,
  Focus,
  Loader2,
  RefreshCw,
  Search,
  Target,
  X,
} from "lucide-react";

import { LearnerProfileGraph } from "@/components/profile/LearnerProfileGraph";
import { Alert, AlertDescription } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Separator } from "@/components/ui/separator";
import { Toggle } from "@/components/ui/toggle";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import { api } from "@/lib/api";
import { formatUserError } from "@/lib/errors";
import { formatShortTime } from "@/lib/format";
import {
  PROFILE_RELATION_META,
  PROFILE_STATUS_FILTERS,
  PROFILE_STATUS_META,
  countNodesByStatus,
  filterLearnerProfileGraph,
  getNodeNeighbors,
} from "@/lib/learnerProfileGraph";
import { cn } from "@/lib/utils";
import type { ProfileNodeStatus } from "@/types/api";

interface LearnerProfileDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
}

function PillList({ items, empty = "暂无" }: { items: string[]; empty?: string }) {
  if (items.length === 0) return <span className="text-xs text-muted-foreground">{empty}</span>;
  return (
    <div className="flex flex-wrap gap-1.5">
      {items.map((item) => (
        <Badge
          key={item}
          variant="secondary"
          className="h-auto max-w-full whitespace-normal break-words px-2.5 py-1 text-left text-[11px] leading-snug font-normal"
        >
          {item}
        </Badge>
      ))}
    </div>
  );
}

function BulletList({ items, empty = "暂无" }: { items: string[]; empty?: string }) {
  if (items.length === 0) return <span className="text-xs text-muted-foreground">{empty}</span>;
  return (
    <ul className="space-y-2">
      {items.map((item) => (
        <li
          key={item}
          className="flex items-start gap-2 text-xs leading-relaxed text-foreground/90"
        >
          <span
            className="mt-[7px] size-1.5 shrink-0 rounded-full bg-primary/75"
            aria-hidden="true"
          />
          <span className="min-w-0 flex-1 break-words">{item}</span>
        </li>
      ))}
    </ul>
  );
}

function Section({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section className="space-y-2">
      <h3 className="text-[11px] font-semibold tracking-wide text-muted-foreground">{title}</h3>
      <div className="text-xs leading-relaxed text-foreground">{children}</div>
    </section>
  );
}

/** 知识点掌握进度比例条，直观呈现各状态分布。 */
function MasteryProgressBar({ counts }: { counts: Record<"all" | ProfileNodeStatus, number> }) {
  const total = counts.all;
  if (total === 0) return null;
  const segments: { status: ProfileNodeStatus; count: number; pct: number }[] = [
    { status: "mastered", count: counts.mastered, pct: (counts.mastered / total) * 100 },
    { status: "learning", count: counts.learning, pct: (counts.learning / total) * 100 },
    { status: "weak", count: counts.weak, pct: (counts.weak / total) * 100 },
  ];
  return (
    <div className="space-y-2 rounded-xl bg-card p-3 shadow-control ring-1 ring-foreground/[0.05] dark:ring-white/[0.07]">
      <div className="flex items-baseline justify-between gap-2">
        <span className="text-[11px] font-semibold text-muted-foreground">知识掌握进度</span>
        <span className="text-[11px] font-medium text-foreground tabular-nums">
          共 {total} 个知识点
        </span>
      </div>
      <div className="flex h-2 w-full overflow-hidden rounded-full bg-secondary">
        {segments.map((seg) =>
          seg.count > 0 ? (
            <div
              key={seg.status}
              className="h-full transition-all duration-300"
              style={{
                width: `${seg.pct}%`,
                backgroundColor: PROFILE_STATUS_META[seg.status].color,
              }}
              title={`${PROFILE_STATUS_META[seg.status].label} ${seg.count}`}
            />
          ) : null,
        )}
      </div>
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[10.5px] text-muted-foreground">
        {segments.map((seg) => (
          <span key={seg.status} className="inline-flex items-center gap-1 tabular-nums">
            <span
              className={cn("size-1.5 rounded-full", PROFILE_STATUS_META[seg.status].dotClass)}
              aria-hidden="true"
            />
            {PROFILE_STATUS_META[seg.status].label} {seg.count}
          </span>
        ))}
      </div>
    </div>
  );
}

/** 以只读大弹窗展示学习画像；无画像时引导继续聊天，不提供初始化或编辑入口。 */
export function LearnerProfileDialog({ open, onOpenChange }: LearnerProfileDialogProps) {
  const [statusFilter, setStatusFilter] = useState<"all" | ProfileNodeStatus>("all");
  const [query, setQuery] = useState("");
  const [focusOnly, setFocusOnly] = useState(false);
  const [selectedNodeId, setSelectedNodeId] = useState<string | null>(null);

  const {
    data,
    isPending,
    isFetching,
    error: queryError,
    refetch,
  } = useQuery({
    queryKey: ["learner-profile"],
    queryFn: ({ signal }) => api.getLearnerProfile(signal),
    enabled: open,
  });

  const profile = data?.profile ?? null;
  const loaded = data !== undefined;
  const loading = isFetching;
  const error = queryError ? formatUserError(queryError, "加载学习画像失败") : "";

  useEffect(() => {
    if (!open) return;
    setSelectedNodeId(null);
    setStatusFilter("all");
    setQuery("");
    setFocusOnly(false);
  }, [open]);

  const refresh = () => {
    void refetch();
  };

  const filteredGraph = useMemo(
    () =>
      profile
        ? filterLearnerProfileGraph(profile.graph, { status: statusFilter, query, focusOnly })
        : { nodes: [], edges: [] },
    [profile, statusFilter, query, focusOnly],
  );
  const visibleNodeIds = useMemo(
    () => new Set(filteredGraph.nodes.map((node) => node.id)),
    [filteredGraph],
  );
  const counts = useMemo(
    () => countNodesByStatus(profile?.graph.nodes ?? []),
    [profile],
  );
  const selectedNode = useMemo(
    () => profile?.graph.nodes.find((node) => node.id === selectedNodeId) ?? null,
    [profile, selectedNodeId],
  );
  const neighbors = useMemo(
    () => (selectedNode && profile ? getNodeNeighbors(selectedNode.id, profile.graph) : []),
    [profile, selectedNode],
  );
  const focusNodes = useMemo(
    () => profile?.graph.nodes.filter((node) => node.is_current_focus) ?? [],
    [profile],
  );
  const weakNodes = useMemo(
    () => profile?.graph.nodes.filter((node) => node.status === "weak") ?? [],
    [profile],
  );

  const handleFilterChange = (next: "all" | ProfileNodeStatus) => {
    setStatusFilter(next);
    setSelectedNodeId(null);
  };

  /** 点击概览标签或邻居卡片时选中节点；若目标被当前筛选隐藏则自动放开筛选。 */
  const handleSelectAndRevealNode = (nodeId: string) => {
    if (!visibleNodeIds.has(nodeId)) {
      setStatusFilter("all");
      setFocusOnly(false);
      setQuery("");
    }
    setSelectedNodeId(nodeId);
  };

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="flex h-[88dvh] w-[calc(100%-2rem)] max-w-[1200px] flex-col gap-0 overflow-hidden p-0">
        <DialogHeader className="shrink-0 gap-1 border-b border-foreground/[0.05] px-5 py-4 pr-14 dark:border-white/[0.06]">
          <div className="flex items-center justify-between gap-3">
            <div className="flex min-w-0 items-center gap-2.5">
              <Brain className="size-4.5 text-primary" aria-hidden="true" />
              <DialogTitle className="truncate font-serif text-[17px] font-medium">学习画像</DialogTitle>
              {profile && (
                <Badge variant="secondary" className="hidden rounded-full px-2 text-[10px] font-normal sm:inline-flex">
                  自动生成 · {formatShortTime(profile.updated_at)} 更新
                </Badge>
              )}
            </div>
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={refresh}
              disabled={loading}
              className="gap-1.5"
            >
              {loading ? (
                <Loader2 className="size-3.5 animate-spin" aria-hidden="true" />
              ) : (
                <RefreshCw className="size-3.5" aria-hidden="true" />
              )}
              <span>刷新</span>
            </Button>
          </div>
          <DialogDescription>
            画像会根据你的聊天对话自动更新，仅供查看，无需手动填写。
          </DialogDescription>
        </DialogHeader>

        {isPending && !error ? (
          <div className="flex flex-1 items-center justify-center gap-2 text-xs text-muted-foreground">
            <Loader2 className="size-4 animate-spin text-primary" aria-hidden="true" />
            <span>正在加载学习画像…</span>
          </div>
        ) : error && !profile ? (
          <div className="flex flex-1 flex-col items-center justify-center gap-3 px-6 text-center">
            <p className="text-sm text-muted-foreground">{error}</p>
            <Button type="button" variant="outline" size="sm" onClick={refresh}>
              重新加载
            </Button>
          </div>
        ) : !profile ? (
          <div className="flex flex-1 flex-col items-center justify-center gap-3 px-6 text-center">
            <div className="flex size-12 items-center justify-center rounded-2xl bg-accent-soft text-primary">
              <Brain className="size-5" aria-hidden="true" />
            </div>
            <div className="space-y-1">
              <h3 className="text-sm font-medium text-foreground">还没有学习画像</h3>
              <p className="max-w-sm text-xs leading-relaxed text-muted-foreground">
                继续聊天后，系统会根据对话自动生成你的学习目标、知识点图谱与讲解偏好。
              </p>
            </div>
            <Button type="button" variant="outline" size="sm" onClick={refresh}>
              刷新查看
            </Button>
          </div>
        ) : (
          <div className="flex min-h-0 flex-1 flex-col overflow-y-auto lg:flex-row lg:overflow-hidden">
            <section className="flex shrink-0 flex-col p-4 lg:min-h-0 lg:flex-1 lg:shrink">
              <div className="mb-3 flex flex-wrap items-center gap-2">
                <ToggleGroup
                  type="single"
                  value={statusFilter}
                  onValueChange={(next) => {
                    if (next) handleFilterChange(next as "all" | ProfileNodeStatus);
                  }}
                  aria-label="按学习状态筛选"
                >
                  {PROFILE_STATUS_FILTERS.map((option) => (
                    <ToggleGroupItem
                      key={option.value}
                      value={option.value}
                      className="h-7 gap-1.5 px-2.5 text-[11px]"
                    >
                      {option.value !== "all" && (
                        <span
                          className={cn("size-1.5 rounded-full", PROFILE_STATUS_META[option.value].dotClass)}
                          aria-hidden="true"
                        />
                      )}
                      <span>{option.label}</span>
                      <span className="text-muted-foreground tabular-nums">{counts[option.value]}</span>
                    </ToggleGroupItem>
                  ))}
                </ToggleGroup>

                <Toggle
                  variant="pill"
                  size="sm"
                  pressed={focusOnly}
                  onPressedChange={(next) => {
                    setFocusOnly(next);
                    setSelectedNodeId(null);
                  }}
                  className="h-8 bg-secondary/75 px-3 text-[11px] hover:bg-secondary data-[state=on]:bg-accent-soft data-[state=on]:text-accent data-[state=on]:ring-1 data-[state=on]:ring-accent/25"
                >
                  <Focus className="size-3" aria-hidden="true" />
                  仅当前关注
                </Toggle>

                <label className="relative ml-auto flex min-w-[160px] flex-1 items-center sm:max-w-[230px]">
                  <Search className="pointer-events-none absolute left-2.5 size-3.5 text-muted-foreground" aria-hidden="true" />
                  <Input
                    value={query}
                    onChange={(event) => setQuery(event.target.value)}
                    placeholder="搜索知识点"
                    aria-label="搜索知识点"
                    className={cn("h-8 pl-8 text-xs", query.length > 0 && "pr-7")}
                  />
                  {query.length > 0 && (
                    <button
                      type="button"
                      onClick={() => setQuery("")}
                      className="absolute right-1.5 flex size-5 items-center justify-center rounded-md text-muted-foreground transition-colors hover:bg-secondary hover:text-foreground"
                      aria-label="清空搜索"
                    >
                      <X className="size-3" aria-hidden="true" />
                    </button>
                  )}
                </label>
              </div>

              <div className="relative h-[54dvh] min-h-[360px] lg:h-auto lg:min-h-0 lg:flex-1">
                {filteredGraph.nodes.length > 0 ? (
                  <LearnerProfileGraph
                    graph={filteredGraph}
                    selectedNodeId={selectedNodeId}
                    onSelectNode={setSelectedNodeId}
                  />
                ) : (
                  <div className="flex h-full min-h-[340px] items-center justify-center rounded-2xl bg-sidebar/55 px-4 text-center text-xs text-muted-foreground">
                    {profile.graph.nodes.length === 0
                      ? "暂无知识点，继续聊天后会自动补充"
                      : "没有符合筛选条件的知识点"}
                  </div>
                )}
                {loading && loaded && (
                  <div className="absolute inset-0 flex items-center justify-center rounded-2xl bg-background/55 backdrop-blur-[1px]">
                    <Loader2 className="size-4 animate-spin text-primary" aria-hidden="true" />
                  </div>
                )}
              </div>
            </section>

            <aside className="flex w-full shrink-0 flex-col gap-4 border-t border-foreground/[0.05] bg-sidebar/45 p-4 dark:border-white/[0.06] lg:max-h-full lg:w-[340px] lg:overflow-y-auto lg:border-t-0 lg:border-l thin-scrollbar">
              {error && (
                <Alert variant="destructive">
                  <AlertCircle aria-hidden="true" />
                  <AlertDescription>刷新失败，当前显示上次加载的画像。</AlertDescription>
                </Alert>
              )}

              {selectedNode ? (
                <div className="space-y-4" aria-live="polite">
                  <button
                    type="button"
                    onClick={() => setSelectedNodeId(null)}
                    className="-ml-1 inline-flex items-center gap-1 rounded-lg px-2 py-1 text-[11px] font-medium text-muted-foreground transition-colors hover:bg-secondary hover:text-foreground"
                  >
                    <ArrowLeft className="size-3.5" aria-hidden="true" />
                    返回画像概览
                  </button>

                  <div className="space-y-2">
                    <h3 className="font-serif text-[17px] font-medium leading-snug text-foreground">
                      {selectedNode.label}
                    </h3>
                    <div className="flex flex-wrap items-center gap-1.5">
                      <span
                        className={cn(
                          "inline-flex items-center gap-1.5 rounded-full px-2 py-0.5 text-[10.5px] font-medium",
                          PROFILE_STATUS_META[selectedNode.status].badgeClass,
                        )}
                      >
                        <span
                          className={cn("size-1.5 rounded-full", PROFILE_STATUS_META[selectedNode.status].dotClass)}
                          aria-hidden="true"
                        />
                        {PROFILE_STATUS_META[selectedNode.status].label}
                      </span>
                      {selectedNode.is_current_focus && (
                        <Badge variant="accent" className="rounded-full px-2 py-0.5 text-[10.5px]">
                          <Target className="size-3" aria-hidden="true" />
                          当前关注
                        </Badge>
                      )}
                    </div>
                  </div>

                  <div className="rounded-xl bg-card p-3 text-xs leading-relaxed text-foreground/90 shadow-control ring-1 ring-foreground/[0.05] dark:ring-white/[0.07]">
                    {selectedNode.note || "暂无补充说明"}
                  </div>

                  <div className="space-y-2">
                    <h4 className="text-[11px] font-semibold tracking-wide text-muted-foreground">
                      关联主题 ({neighbors.length})
                    </h4>
                    {neighbors.length > 0 ? (
                      <ul className="space-y-1.5">
                        {neighbors.map((neighbor) => {
                          const relMeta = PROFILE_RELATION_META[neighbor.relation];
                          const statusMeta = PROFILE_STATUS_META[neighbor.status];
                          return (
                            <li key={neighbor.key}>
                              <button
                                type="button"
                                onClick={() => handleSelectAndRevealNode(neighbor.nodeId)}
                                className="flex w-full items-center gap-2 rounded-xl bg-card px-2.5 py-2 text-left shadow-control ring-1 ring-foreground/[0.05] transition-all hover:bg-secondary/60 hover:ring-foreground/[0.12] dark:ring-white/[0.07]"
                              >
                                <span
                                  className={cn(
                                    "shrink-0 rounded-full px-1.5 py-px text-[9.5px] font-medium ring-1",
                                    relMeta.pillClass,
                                  )}
                                >
                                  {neighbor.roleLabel}
                                </span>
                                <span className="min-w-0 flex-1 truncate text-xs font-medium text-foreground">
                                  {neighbor.label}
                                </span>
                                <span
                                  className={cn("size-2 shrink-0 rounded-full", statusMeta.dotClass)}
                                  title={statusMeta.label}
                                  aria-label={statusMeta.label}
                                />
                              </button>
                            </li>
                          );
                        })}
                      </ul>
                    ) : (
                      <p className="text-xs text-muted-foreground">暂无关联主题</p>
                    )}
                  </div>
                </div>
              ) : (
                <div className="flex flex-col gap-4">
                  <MasteryProgressBar counts={counts} />

                  {(focusNodes.length > 0 || weakNodes.length > 0) && (
                    <div className="space-y-3">
                      {focusNodes.length > 0 && (
                        <div className="space-y-1.5">
                          <h4 className="text-[11px] font-semibold tracking-wide text-muted-foreground">
                            当前关注
                          </h4>
                          <div className="flex flex-wrap gap-1.5">
                            {focusNodes.map((node) => (
                              <button
                                key={node.id}
                                type="button"
                                onClick={() => handleSelectAndRevealNode(node.id)}
                                className="inline-flex max-w-full items-center gap-1.5 rounded-full bg-accent-soft px-2.5 py-1 text-left text-[11px] font-medium text-accent ring-1 ring-accent/20 transition-colors hover:bg-accent/15"
                              >
                                <span className="size-1.5 shrink-0 rounded-full bg-primary" aria-hidden="true" />
                                <span className="truncate">{node.label}</span>
                              </button>
                            ))}
                          </div>
                        </div>
                      )}
                      {weakNodes.length > 0 && (
                        <div className="space-y-1.5">
                          <h4 className="text-[11px] font-semibold tracking-wide text-muted-foreground">
                            待加强
                          </h4>
                          <div className="flex flex-wrap gap-1.5">
                            {weakNodes.map((node) => (
                              <button
                                key={node.id}
                                type="button"
                                onClick={() => handleSelectAndRevealNode(node.id)}
                                className="inline-flex max-w-full items-center gap-1.5 rounded-full bg-[var(--warning-soft)] px-2.5 py-1 text-left text-[11px] font-medium text-[var(--warning)] ring-1 ring-[var(--warning)]/25 transition-opacity hover:opacity-85"
                              >
                                <span className="size-1.5 shrink-0 rounded-full bg-[var(--warning)]" aria-hidden="true" />
                                <span className="truncate">{node.label}</span>
                              </button>
                            ))}
                          </div>
                        </div>
                      )}
                    </div>
                  )}

                  <Separator />

                  <Section title="画像摘要">
                    <div className="rounded-xl bg-card p-3 text-xs leading-relaxed text-foreground/90 shadow-control ring-1 ring-foreground/[0.05] dark:ring-white/[0.07]">
                      <p className="whitespace-pre-wrap">{profile.summary || "暂无"}</p>
                    </div>
                  </Section>

                  <Section title="学习目标">
                    <BulletList items={profile.learning_goals} />
                  </Section>

                  <Section title="背景与经验">
                    <p className="whitespace-pre-wrap text-foreground/90">{profile.background || "暂无"}</p>
                  </Section>

                  <Section title="讲解偏好">
                    <BulletList items={profile.explanation_preferences} />
                  </Section>

                  <Section title="常用编程语言">
                    <PillList items={profile.preferred_languages} />
                  </Section>

                  <p className="text-[11px] leading-relaxed text-muted-foreground">
                    点击图中节点查看详细笔记与关联路径，悬停可高亮邻接关系。
                  </p>
                </div>
              )}
            </aside>
          </div>
        )}
      </DialogContent>
    </Dialog>
  );
}
