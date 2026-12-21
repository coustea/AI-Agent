// LearnerProfileDialog.tsx 基于 TanStack Query 展示自动生成的只读学习画像摘要、知识图谱与节点详情。
import { useEffect, useMemo, useState, type ReactNode } from "react";
import { useQuery } from "@tanstack/react-query";
import {
  AlertCircle,
  Brain,
  Focus,
  Loader2,
  RefreshCw,
  Search,
  Target,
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
import { formatShortTime } from "@/lib/format";
import {
  PROFILE_RELATION_META,
  PROFILE_STATUS_FILTERS,
  PROFILE_STATUS_META,
  countNodesByStatus,
  filterLearnerProfileGraph,
  getNodeRelationLines,
} from "@/lib/learnerProfileGraph";
import { cn } from "@/lib/utils";
import type { ProfileNodeStatus } from "@/types/api";

interface LearnerProfileDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
}

function TagList({ items, empty = "暂无" }: { items: string[]; empty?: string }) {
  if (items.length === 0) return <span className="text-xs text-muted-foreground">{empty}</span>;
  return (
    <div className="flex flex-wrap gap-1.5">
      {items.map((item) => (
        <Badge key={item} variant="secondary" className="px-2 py-0.5 text-[11px] font-normal">
          {item}
        </Badge>
      ))}
    </div>
  );
}

function Section({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section className="space-y-1.5">
      <h3 className="text-[11.5px] font-semibold text-muted-foreground">{title}</h3>
      <div className="text-xs leading-relaxed text-foreground">{children}</div>
    </section>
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
  const error = queryError instanceof Error ? queryError.message : queryError ? "加载学习画像失败" : "";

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
  const counts = useMemo(
    () => countNodesByStatus(profile?.graph.nodes ?? []),
    [profile],
  );
  const selectedNode = useMemo(
    () => profile?.graph.nodes.find((node) => node.id === selectedNodeId) ?? null,
    [profile, selectedNodeId],
  );
  const relationLines = useMemo(
    () => (selectedNode && profile ? getNodeRelationLines(selectedNode.id, profile.graph) : []),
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

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="flex h-[88dvh] w-[calc(100%-2rem)] max-w-[1180px] flex-col gap-0 overflow-hidden p-0">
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
                    <ToggleGroupItem key={option.value} value={option.value} className="h-7 px-2.5 text-[11px]">
                      {option.label} {counts[option.value]}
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
                  className="h-8 bg-secondary/75 px-3 text-[11px] hover:bg-secondary"
                >
                  <Focus className="size-3" aria-hidden="true" />
                  仅当前关注
                </Toggle>

                <label className="relative ml-auto flex min-w-[150px] flex-1 items-center sm:max-w-[220px]">
                  <Search className="pointer-events-none absolute left-2.5 size-3.5 text-muted-foreground" aria-hidden="true" />
                  <Input
                    value={query}
                    onChange={(event) => setQuery(event.target.value)}
                    placeholder="搜索知识点"
                    aria-label="搜索知识点"
                    className="h-8 pl-8 text-xs"
                  />
                </label>
              </div>

              <div className="relative h-[52dvh] min-h-[340px] lg:h-auto lg:min-h-0 lg:flex-1">
                {filteredGraph.nodes.length > 0 ? (
                  <LearnerProfileGraph graph={filteredGraph} onSelectNode={setSelectedNodeId} />
                ) : (
                  <div className="flex h-full min-h-[320px] items-center justify-center rounded-2xl bg-sidebar/55 px-4 text-center text-xs text-muted-foreground">
                    {profile.graph.nodes.length === 0
                      ? "暂无知识点，继续聊天后会自动补充"
                      : "没有符合筛选条件的知识点"}
                  </div>
                )}
                {loading && loaded && (
                  <div className="absolute inset-0 flex items-center justify-center rounded-xl bg-background/55 backdrop-blur-[1px]">
                    <Loader2 className="size-4 animate-spin text-primary" aria-hidden="true" />
                  </div>
                )}
              </div>

              <div className="mt-3 flex flex-wrap items-center gap-x-4 gap-y-1 text-[10.5px] text-muted-foreground">
                {(Object.keys(PROFILE_RELATION_META) as Array<keyof typeof PROFILE_RELATION_META>).map((relation) => (
                  <span key={relation} className="inline-flex items-center gap-1.5">
                    <span
                      className="h-px w-5"
                      style={{
                        borderTop: `1.5px ${PROFILE_RELATION_META[relation].dash ? "dashed" : "solid"} ${PROFILE_RELATION_META[relation].color}`,
                      }}
                      aria-hidden="true"
                    />
                    {PROFILE_RELATION_META[relation].label}
                  </span>
                ))}
              </div>
            </section>

            <aside className="flex w-full shrink-0 flex-col gap-4 border-t border-foreground/[0.05] bg-sidebar/45 p-4 dark:border-white/[0.06] lg:max-h-full lg:w-[340px] lg:overflow-y-auto lg:border-t-0 lg:border-l thin-scrollbar">
              {error && (
                <Alert variant="destructive">
                  <AlertCircle aria-hidden="true" />
                  <AlertDescription>刷新失败，当前显示上次加载的画像。</AlertDescription>
                </Alert>
              )}
              <Section title="画像摘要">
                <p className="whitespace-pre-wrap text-foreground/90">{profile.summary || "暂无"}</p>
              </Section>
              <Section title="学习目标">
                <TagList items={profile.learning_goals} />
              </Section>
              <Section title="背景与经验">
                <p className="whitespace-pre-wrap text-foreground/90">{profile.background || "暂无"}</p>
              </Section>
              <Section title="讲解偏好">
                <TagList items={profile.explanation_preferences} />
              </Section>
              <Section title="常用编程语言">
                <TagList items={profile.preferred_languages} />
              </Section>

              <Separator />

              {selectedNode ? (
                <div className="space-y-3" aria-live="polite">
                  <div className="flex items-start justify-between gap-2">
                    <h3 className="text-sm font-semibold leading-snug text-foreground">{selectedNode.label}</h3>
                    <span
                      className={cn(
                        "shrink-0 rounded-full px-2 py-0.5 text-[10px] font-medium",
                        PROFILE_STATUS_META[selectedNode.status].badgeClass,
                      )}
                    >
                      {PROFILE_STATUS_META[selectedNode.status].label}
                    </span>
                  </div>
                  {selectedNode.is_current_focus && (
                    <Badge variant="accent" className="rounded-full px-2 py-0.5 text-[10px]">
                      <Target className="size-3" aria-hidden="true" />
                      当前关注
                    </Badge>
                  )}
                  <p className="text-xs leading-relaxed text-foreground/90">
                    {selectedNode.note || "暂无补充说明"}
                  </p>
                  <div className="space-y-1.5">
                    <h4 className="text-[11.5px] font-semibold text-muted-foreground">
                      关联主题
                    </h4>
                    {relationLines.length > 0 ? (
                      <ul className="space-y-1 text-xs text-foreground/90">
                        {relationLines.map((line) => (
                          <li key={line.key} className="rounded-lg bg-card px-2.5 py-1.5 shadow-control ring-1 ring-foreground/[0.04] dark:ring-white/[0.06]">
                            {line.text}
                          </li>
                        ))}
                      </ul>
                    ) : (
                      <p className="text-xs text-muted-foreground">暂无关联主题</p>
                    )}
                  </div>
                </div>
              ) : (
                <div className="space-y-3">
                  <h3 className="text-xs font-semibold text-foreground">画像概览</h3>
                  <div className="space-y-1.5">
                    <h4 className="text-[11px] font-medium text-muted-foreground">当前关注</h4>
                    <TagList items={focusNodes.map((node) => node.label)} />
                  </div>
                  <div className="space-y-1.5">
                    <h4 className="text-[11px] font-medium text-muted-foreground">待加强</h4>
                    <TagList items={weakNodes.map((node) => node.label)} />
                  </div>
                  <p className="text-[11px] leading-relaxed text-muted-foreground">
                    点击图中的知识点可查看学习表现与关联主题。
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
