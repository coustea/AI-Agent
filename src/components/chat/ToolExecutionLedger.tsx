import { memo, useEffect, useMemo, useState } from "react";
import {
  BookOpen,
  Bot,
  Check,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Circle,
  CircleAlert,
  Compass,
  Cpu,
  Eye,
  FileCode2,
  FilePlus2,
  FileText,
  FolderOpen,
  FolderSearch,
  Globe,
  ListTodo,
  Loader2,
  Search,
  Terminal,
  Trash2,
  Wrench,
  type LucideIcon,
} from "lucide-react";

import { CopyButton } from "@/components/chat/CopyButton";
import { Badge } from "@/components/ui/badge";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import { Progress } from "@/components/ui/progress";
import { useNowTicker } from "@/hooks/useNowTicker";
import { formatBytes } from "@/lib/files";
import { formatElapsed } from "@/lib/format";
import { formatAgentLabel } from "@/lib/messageTimeline";
import { cn } from "@/lib/utils";
import type { ToolStep } from "@/types/api";

interface ToolMeta {
  shortName: string;
  verb: string;
  icon: LucideIcon;
}

const TOOL_META: Record<string, ToolMeta> = {
  execute: { shortName: "Bash", verb: "运行命令", icon: Terminal },
  read_file: { shortName: "Read", verb: "读取文件", icon: FileText },
  write_file: { shortName: "Write", verb: "创建文件", icon: FilePlus2 },
  edit_file: { shortName: "Edit", verb: "编辑文件", icon: FileCode2 },
  delete: { shortName: "Delete", verb: "删除文件", icon: Trash2 },
  ls: { shortName: "List", verb: "浏览目录", icon: FolderOpen },
  glob: { shortName: "Glob", verb: "匹配文件", icon: FolderSearch },
  grep: { shortName: "Grep", verb: "检索内容", icon: Search },
  write_todos: { shortName: "Todos", verb: "更新计划", icon: ListTodo },
  web_search: { shortName: "WebSearch", verb: "联网搜索", icon: Globe },
  search_knowledge: { shortName: "知识库", verb: "检索本地知识库", icon: BookOpen },
  review: { shortName: "Review", verb: "图像审阅", icon: Eye },
  task: { shortName: "SubAgent", verb: "委派子代理", icon: Bot },
};

function getToolMeta(name: string): ToolMeta & { runningVerb: string } {
  const entry = TOOL_META[name];
  if (entry) return { ...entry, runningVerb: `正在${entry.verb}` };
  const display = name.includes("__") ? name.split("__").slice(-1)[0]! : name;
  return {
    shortName: display,
    verb: display,
    runningVerb: `正在调用 ${display}`,
    icon: Wrench,
  };
}

function pickStringField(obj: Record<string, unknown> | null, ...keys: string[]): string {
  if (!obj) return "";
  for (const k of keys) {
    const v = obj[k];
    if (typeof v === "string" && v.trim()) return v.trim();
  }
  return "";
}

function extractTargetSummary(name: string, rawArgs?: Record<string, unknown>): string {
  if (!rawArgs) return "";
  if (name === "execute") return pickStringField(rawArgs, "command");
  if (name === "read_file" || name === "edit_file" || name === "delete") {
    return pickStringField(rawArgs, "file_path", "path");
  }
  if (name === "write_file") {
    const filePath = pickStringField(rawArgs, "file_path", "path");
    const sizeHint =
      typeof rawArgs.bytes === "number"
        ? formatBytes(rawArgs.bytes)
        : typeof rawArgs.characters === "number"
          ? `${rawArgs.characters} 字符`
          : "";
    return filePath && sizeHint ? `${filePath} (${sizeHint})` : filePath || sizeHint;
  }
  if (name === "ls") return pickStringField(rawArgs, "path");
  if (name === "grep" || name === "glob") return pickStringField(rawArgs, "pattern");
  if (name === "web_search" || name === "search_knowledge") return pickStringField(rawArgs, "query");
  if (name === "review") return pickStringField(rawArgs, "prompt", "url");
  if (name === "write_todos" && Array.isArray(rawArgs.todos)) return `${rawArgs.todos.length} 项任务`;
  if (name === "task") {
    const kind = pickStringField(rawArgs, "subagent_type");
    const desc = pickStringField(rawArgs, "description");
    return kind && desc ? `[${kind}] ${desc}` : kind || desc;
  }
  const fallback = Object.values(rawArgs).find((v) => typeof v === "string" && v.trim());
  return typeof fallback === "string" ? fallback.trim() : "";
}

interface TodoEntry {
  content: string;
  status?: string;
}

function extractTodos(rawArgs?: Record<string, unknown>): TodoEntry[] | null {
  if (!rawArgs || !Array.isArray(rawArgs.todos)) return null;
  const rows: TodoEntry[] = [];
  for (const item of rawArgs.todos) {
    if (item && typeof item === "object") {
      const rec = item as Record<string, unknown>;
      const content = pickStringField(rec, "content");
      if (content) {
        rows.push({
          content,
          status: typeof rec.status === "string" ? rec.status : undefined,
        });
      }
    }
  }
  return rows.length > 0 ? rows : null;
}

function AgentRoleBadge({ agent }: { agent: string }) {
  const Icon = agent === "explorer" ? Compass : agent === "worker" ? Cpu : Bot;
  const variant = agent === "worker" ? "success" : agent === "explorer" ? "accent" : "secondary";
  return (
    <Badge variant={variant} className="px-1.5 py-px text-[10.5px]">
      <Icon className="size-2.5" aria-hidden="true" />
      <span>{formatAgentLabel(agent)}</span>
    </Badge>
  );
}

function TodoProgressList({ todos }: { todos: TodoEntry[] }) {
  const doneCount = todos.filter((t) => t.status === "completed").length;
  const pct = Math.round((doneCount / todos.length) * 100);

  return (
    <div className="mt-2 rounded-xl border border-border/80 bg-sidebar/70 p-3">
      <div className="mb-2 flex items-center justify-between gap-2 text-[11px] text-muted-foreground">
        <span className="font-medium text-foreground/85">任务进度</span>
        <span className="font-mono tabular-nums">
          {doneCount} / {todos.length}
        </span>
      </div>
      <Progress value={pct} className="mb-2.5 h-1.5" />
      <ul className="space-y-1.5 text-[12.5px]">
        {todos.map((item, i) => {
          const done = item.status === "completed";
          const inProgress = item.status === "in_progress";
          return (
            <li key={`${item.content}-${i}`} className="flex items-start gap-2">
              {done ? (
                <CheckCircle2 className="mt-0.5 size-3.5 shrink-0 text-success" aria-hidden="true" />
              ) : inProgress ? (
                <Loader2 className="mt-0.5 size-3.5 shrink-0 animate-spin text-primary" aria-hidden="true" />
              ) : (
                <Circle className="mt-0.5 size-3.5 shrink-0 text-muted-foreground/65" aria-hidden="true" />
              )}
              <span
                className={cn(
                  "leading-snug",
                  done
                    ? "text-muted-foreground line-through"
                    : inProgress
                      ? "font-medium text-foreground"
                      : "text-foreground/90",
                )}
              >
                {item.content}
              </span>
            </li>
          );
        })}
      </ul>
    </div>
  );
}

function StepStatusNode({ status }: { status: ToolStep["status"] }) {
  if (status === "running") {
    return (
      <span
        aria-hidden="true"
        className="flex size-4.5 shrink-0 items-center justify-center rounded-full bg-accent-soft text-accent ring-1 ring-primary/30"
      >
        <Loader2 className="size-2.5 animate-spin" />
      </span>
    );
  }
  if (status === "failed") {
    return (
      <span
        aria-hidden="true"
        className="flex size-4.5 shrink-0 items-center justify-center rounded-full bg-destructive-subtle text-destructive ring-1 ring-destructive/30"
      >
        <CircleAlert className="size-2.5" />
      </span>
    );
  }
  if (status === "cancelled") {
    return (
      <span
        aria-hidden="true"
        className="flex size-4.5 shrink-0 items-center justify-center rounded-full bg-muted text-muted-foreground"
      >
        <Circle className="size-2.5" />
      </span>
    );
  }
  return (
    <span
      aria-hidden="true"
      className="flex size-4.5 shrink-0 items-center justify-center rounded-full bg-success-soft text-success"
    >
      <Check className="size-2.5 stroke-[2.5]" />
    </span>
  );
}

function ToolRailRow({
  step,
  childSteps,
  now,
  defaultExpanded,
  isLast,
}: {
  step: ToolStep;
  childSteps?: ToolStep[];
  now: number | null;
  defaultExpanded: boolean;
  isLast: boolean;
}) {
  const meta = getToolMeta(step.name);
  const ToolIcon = meta.icon;
  const target = extractTargetSummary(step.name, step.args);
  const todos = step.name === "write_todos" ? extractTodos(step.args) : null;
  const isBash = step.name === "execute";
  const hasSources = Boolean(step.sources && step.sources.length > 0);
  const derivedResult = step.result?.trim() ?? "";
  const resultText =
    derivedResult ||
    (step.result !== undefined
      ? step.name === "search_knowledge" && step.sources
        ? `检索到 ${step.sources.length} 篇资料`
        : "无输出"
      : "");
  const exitPrefix =
    step.exitCode !== undefined && step.exitCode !== 0 ? `exit_code=${step.exitCode} · ` : "";
  const displayResult = `${exitPrefix}${resultText}`;
  const hasOutputBlock = Boolean(
    hasSources || (isBash && (target || displayResult)) || (!todos && displayResult),
  );
  const [expanded, setExpanded] = useState((defaultExpanded || hasSources) && hasOutputBlock);

  useEffect(() => {
    if ((step.status === "failed" || hasSources) && hasOutputBlock) {
      setExpanded(true);
    }
  }, [step.status, hasSources, hasOutputBlock]);

  const detailText = isBash
    ? [target ? `$ ${target}` : "", displayResult].filter(Boolean).join("\n")
    : displayResult;

  const liveElapsedMs =
    step.status === "running" && now !== null && step.startedAt !== undefined
      ? Math.max(step.elapsedMs ?? 0, now - step.startedAt)
      : step.elapsedMs;

  const headerContent = (
    <>
      <ToolIcon className="size-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
      <span className="shrink-0 font-medium text-foreground">{meta.verb}</span>
      {step.agent !== "tutor" && <AgentRoleBadge agent={step.agent} />}
      {target && (
        <span
          title={target}
          className={cn(
            "min-w-0 flex-1 truncate text-[12.5px] text-muted-foreground",
            !["web_search", "search_knowledge", "write_todos", "review"].includes(step.name) &&
              "font-mono",
          )}
        >
          {target}
        </span>
      )}
      <span className="ml-auto flex shrink-0 items-center gap-1.5 font-mono text-[11px] tabular-nums text-muted-foreground">
        {step.status === "running" ? (
          <span className={cn("text-accent", liveElapsedMs === undefined && "font-sans")}>
            {liveElapsedMs !== undefined ? formatElapsed(liveElapsedMs) : "运行中…"}
          </span>
        ) : step.status === "failed" ? (
          <span className="font-sans font-medium text-destructive">失败</span>
        ) : step.status === "cancelled" ? (
          <span className="font-sans">已取消</span>
        ) : step.elapsedMs !== undefined ? (
          <span>{formatElapsed(step.elapsedMs)}</span>
        ) : null}
        {hasOutputBlock &&
          (expanded ? (
            <ChevronDown
              className="size-3.5 opacity-60 transition-opacity group-hover/step:opacity-100"
              aria-hidden="true"
            />
          ) : (
            <ChevronRight
              className="size-3.5 opacity-45 transition-opacity group-hover/step:opacity-100"
              aria-hidden="true"
            />
          ))}
      </span>
    </>
  );

  return (
    <div className="relative flex gap-2.5">
      <div className="flex flex-col items-center pt-0.5">
        <StepStatusNode status={step.status} />
        {!isLast && <span aria-hidden="true" className="mt-1 w-px flex-1 bg-border/80" />}
      </div>

      <div className={cn("min-w-0 flex-1", !isLast && "pb-3")}>
        {hasOutputBlock ? (
          <Collapsible open={expanded} onOpenChange={setExpanded}>
            <CollapsibleTrigger className="group/step -mx-1.5 flex w-[calc(100%+0.75rem)] cursor-pointer items-center gap-1.5 rounded-lg px-1.5 py-0.5 text-left text-[13px] leading-snug transition-colors hover:bg-muted/60">
              {headerContent}
            </CollapsibleTrigger>

            {todos && <TodoProgressList todos={todos} />}

            <CollapsibleContent forceMount className="data-[state=closed]:hidden">
              {step.sources?.length ? (
                <ul className="mt-2 space-y-1.5">
                  {step.sources.map((source, idx) => {
                    const isPersonal = source.source_type === "personal";
                    return (
                      <li
                        key={`${source.url || source.title}-${source.heading}-${idx}`}
                        className="flex flex-wrap items-center gap-x-2 gap-y-1 rounded-lg border border-border/75 bg-sidebar/60 px-2.5 py-1.5 text-xs leading-snug"
                      >
                        {isPersonal && (
                          <Badge variant="accent" className="px-1.5 py-px text-[10.5px]">
                            个人知识库{source.collection_name ? ` · ${source.collection_name}` : ""}
                          </Badge>
                        )}
                        {source.url ? (
                          <a
                            href={source.url}
                            target="_blank"
                            rel="noopener noreferrer"
                            className="font-medium text-foreground underline decoration-border underline-offset-2 transition-colors hover:text-accent hover:decoration-accent"
                          >
                            {source.title}
                            {source.heading !== source.title && ` · ${source.heading}`}
                          </a>
                        ) : (
                          <span className="font-medium text-foreground">
                            {source.title}
                            {source.heading && source.heading !== source.title && ` · ${source.heading}`}
                          </span>
                        )}
                        {source.license && (
                          <span className="ml-auto text-[10.5px] text-muted-foreground">
                            {source.license}
                          </span>
                        )}
                      </li>
                    );
                  })}
                </ul>
              ) : (
                detailText && (
                  <div
                    className={cn(
                      "relative mt-2 overflow-hidden rounded-lg bg-sidebar/80",
                      step.status === "failed" && "bg-destructive-subtle/50 ring-1 ring-destructive/25",
                    )}
                  >
                    <div className="absolute top-1.5 right-1.5">
                      <CopyButton text={detailText} label="复制输出" iconOnly />
                    </div>
                    <pre className="max-h-52 overflow-auto py-2.5 pr-9 pl-3 font-mono text-[12px] leading-relaxed whitespace-pre-wrap break-words text-foreground/90 thin-scrollbar">
                      {isBash && target ? (
                        <>
                          <span className="select-all text-muted-foreground">$ {target}</span>
                          {displayResult ? `\n${displayResult}` : ""}
                        </>
                      ) : (
                        detailText
                      )}
                    </pre>
                  </div>
                )
              )}
            </CollapsibleContent>
          </Collapsible>
        ) : (
          <>
            <div className="flex w-full items-center gap-1.5 py-0.5 text-left text-[13px] leading-snug">
              {headerContent}
            </div>
            {todos && <TodoProgressList todos={todos} />}
          </>
        )}

        {childSteps && childSteps.length > 0 && (
          <div className="mt-2 rounded-xl bg-sidebar/75 p-2.5">
            {childSteps.map((child, childIdx) => (
              <ToolRailRow
                key={`${child.agent}:${child.parentCallId ?? ""}:${child.callId}`}
                step={child}
                now={now}
                defaultExpanded={child.status === "failed"}
                isLast={childIdx === childSteps.length - 1}
              />
            ))}
          </div>
        )}
      </div>
    </div>
  );
}

export const ToolExecutionLedger = memo(function ToolExecutionLedger({
  steps,
}: {
  steps: ToolStep[];
}) {
  const hasRunning = steps.some((s) => s.status === "running");
  const hasFailed = steps.some((s) => s.status === "failed");
  const [open, setOpen] = useState(hasRunning || hasFailed);
  const now = useNowTicker(hasRunning, 250);

  useEffect(() => {
    if (hasRunning) setOpen(true);
  }, [hasRunning]);

  const { topLevel, childrenByParent } = useMemo(() => {
    const callIds = new Set(steps.map((s) => s.callId));
    const byParent = new Map<string, ToolStep[]>();
    const roots: ToolStep[] = [];
    for (const step of steps) {
      if (step.parentCallId && callIds.has(step.parentCallId)) {
        const bucket = byParent.get(step.parentCallId);
        if (bucket) bucket.push(step);
        else byParent.set(step.parentCallId, [step]);
      } else {
        roots.push(step);
      }
    }
    return { topLevel: roots, childrenByParent: byParent };
  }, [steps]);

  if (steps.length === 0) return null;

  const activeStep = steps.findLast((s) => s.status === "running");
  const failedCount = steps.filter((s) => s.status === "failed").length;
  const totalElapsed = steps.reduce((sum, s) => sum + (s.elapsedMs ?? 0), 0);
  const uniqueShortNames = Array.from(new Set(steps.map((s) => getToolMeta(s.name).shortName)));
  const subAgents = Array.from(new Set(steps.map((s) => s.agent).filter((a) => a !== "tutor")));

  const activeTarget = activeStep ? extractTargetSummary(activeStep.name, activeStep.args) : "";
  const activeVerb = activeStep ? getToolMeta(activeStep.name).runningVerb : "";

  return (
    <Collapsible
      open={open}
      onOpenChange={setOpen}
      className={cn(
        "my-2 overflow-hidden rounded-xl transition-colors",
        hasRunning
          ? "bg-accent-soft/40 ring-1 ring-primary/25"
          : hasFailed
            ? "bg-destructive-subtle/35 ring-1 ring-destructive/25"
            : "bg-card shadow-card ring-1 ring-foreground/[0.05] dark:ring-white/[0.07]",
      )}
    >
      <CollapsibleTrigger className="flex w-full cursor-pointer select-none items-center gap-2 px-3 py-2 text-left text-[13px] text-muted-foreground transition-colors hover:bg-muted/50 hover:text-foreground">
        {activeStep ? (
          <>
            <span className="flex size-5 shrink-0 items-center justify-center rounded-md bg-accent-soft text-accent">
              <Loader2 className="size-3 animate-spin" aria-hidden="true" />
            </span>
            <span className="shrink-0 font-medium text-foreground">{activeVerb}</span>
            {activeStep.agent !== "tutor" && <AgentRoleBadge agent={activeStep.agent} />}
            {activeTarget && (
              <span className="min-w-0 truncate font-mono text-[12px] text-muted-foreground">
                {activeTarget}
              </span>
            )}
          </>
        ) : (
          <>
            <span
              className={cn(
                "flex size-5 shrink-0 items-center justify-center rounded-md",
                hasFailed
                  ? "bg-destructive-subtle text-destructive"
                  : "bg-success-soft text-success",
              )}
            >
              {hasFailed ? (
                <CircleAlert className="size-3" aria-hidden="true" />
              ) : (
                <Check className="size-3 stroke-[2.5]" aria-hidden="true" />
              )}
            </span>
            <span className="shrink-0 font-medium text-foreground">
              已调用 {steps.length} 个工具
            </span>
            {failedCount > 0 && (
              <Badge variant="destructive" className="px-1.5 py-px text-[10.5px]">
                {failedCount} 项失败
              </Badge>
            )}
            {subAgents.map((agent) => (
              <AgentRoleBadge key={agent} agent={agent} />
            ))}
            <span className="hidden min-w-0 truncate font-mono text-[11.5px] text-muted-foreground sm:inline">
              {uniqueShortNames.slice(0, 3).join(", ")}
              {uniqueShortNames.length > 3 ? ` +${uniqueShortNames.length - 3}` : ""}
            </span>
          </>
        )}

        <span className="ml-auto flex shrink-0 items-center gap-1.5">
          {!activeStep && totalElapsed > 0 && (
            <span className="font-mono text-[11px] tabular-nums text-muted-foreground">
              {formatElapsed(totalElapsed)}
            </span>
          )}
          <ChevronRight
            className={cn(
              "size-3.5 shrink-0 text-muted-foreground transition-transform duration-150",
              open && "rotate-90",
            )}
            aria-hidden="true"
          />
        </span>
      </CollapsibleTrigger>

      <CollapsibleContent
        forceMount
        className="border-t border-foreground/[0.045] bg-card px-3.5 py-3 data-[state=closed]:hidden dark:border-white/[0.05]"
      >
        {topLevel.map((step, index) => (
          <ToolRailRow
            key={`${step.agent}:${step.parentCallId ?? ""}:${step.callId}`}
            step={step}
            childSteps={childrenByParent.get(step.callId)}
            now={now}
            defaultExpanded={step.status === "failed" || (topLevel.length === 1 && index === 0)}
            isLast={index === topLevel.length - 1}
          />
        ))}
      </CollapsibleContent>
    </Collapsible>
  );
});
