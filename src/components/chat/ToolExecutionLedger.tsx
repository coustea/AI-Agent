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
  const obj = rawArgs;

  if (name === "execute") return pickStringField(obj, "command");
  if (name === "read_file" || name === "edit_file" || name === "delete") {
    return pickStringField(obj, "file_path", "path");
  }
  if (name === "write_file") {
    const filePath = pickStringField(obj, "file_path", "path");
    const sizeHint =
      typeof obj.bytes === "number"
        ? formatBytes(obj.bytes)
        : typeof obj.characters === "number"
          ? `${obj.characters} 字符`
          : "";
    return filePath && sizeHint ? `${filePath} (${sizeHint})` : filePath || sizeHint;
  }
  if (name === "ls") return pickStringField(obj, "path");
  if (name === "grep" || name === "glob") return pickStringField(obj, "pattern");
  if (name === "web_search" || name === "search_knowledge") return pickStringField(obj, "query");
  if (name === "review") return pickStringField(obj, "prompt", "image_url");
  if (name === "write_todos" && Array.isArray(obj.todos)) return `${obj.todos.length} 项任务`;
  if (name === "task") {
    const kind = pickStringField(obj, "subagent_type");
    const desc = pickStringField(obj, "description");
    return kind && desc ? `[${kind}] ${desc}` : kind || desc;
  }

  const fallback = Object.values(obj).find((v) => typeof v === "string" && v.trim());
  return typeof fallback === "string" ? fallback.trim() : "";
}

interface TodoEntry {
  content: string;
  status?: string;
}

function extractTodos(rawArgs?: Record<string, unknown>): TodoEntry[] | null {
  const obj = rawArgs ?? null;
  if (!obj || !Array.isArray(obj.todos)) return null;
  const rows: TodoEntry[] = [];
  for (const item of obj.todos) {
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

function ToolRailRow({
  step,
  childSteps,
  now,
  defaultExpanded,
}: {
  step: ToolStep;
  childSteps?: ToolStep[];
  now: number | null;
  defaultExpanded: boolean;
}) {
  const meta = getToolMeta(step.name);
  const ToolIcon = meta.icon;
  const target = extractTargetSummary(step.name, step.args);
  const todos = step.name === "write_todos" ? extractTodos(step.args) : null;
  const isBash = step.name === "execute";
  const hasOutputBlock = Boolean((isBash && (target || step.result)) || (!todos && step.result));
  const [expanded, setExpanded] = useState(defaultExpanded && hasOutputBlock);

  useEffect(() => {
    if (step.status === "failed" && hasOutputBlock) {
      setExpanded(true);
    }
  }, [step.status, hasOutputBlock]);

  const detailText = isBash
    ? [target ? `$ ${target}` : "", step.result?.trim() ?? ""].filter(Boolean).join("\n")
    : (step.result?.trim() ?? "");

  const liveElapsedMs =
    step.status === "running" && now !== null && step.startedAt !== undefined
      ? Math.max(step.elapsedMs ?? 0, now - step.startedAt)
      : step.elapsedMs;

  const agentBadge = step.agent !== "tutor" ? formatAgentLabel(step.agent) : null;

  const headerContent = (
    <>
      <ToolIcon className="mt-0.5 size-3.5 shrink-0 self-center text-muted-foreground" aria-hidden="true" />
      <span className="shrink-0 font-medium text-foreground/90">{meta.verb}</span>
      {agentBadge && (
        <span className="shrink-0 rounded border border-border bg-muted/70 px-1.5 py-px font-mono text-[10px] font-medium text-muted-foreground">
          {agentBadge}
        </span>
      )}
      {target && (
        <span
          title={target}
          className={cn(
            "min-w-0 flex-1 truncate text-[12.5px] text-muted-foreground",
            !["web_search", "search_knowledge", "write_todos", "review"].includes(step.name) && "font-mono",
          )}
        >
          {target}
        </span>
      )}
      <span className="ml-auto flex shrink-0 items-center gap-1 font-mono text-[11.5px] tabular-nums text-muted-foreground">
        {step.status === "running" ? (
          <span className={liveElapsedMs !== undefined ? "" : "font-sans"}>
            {liveElapsedMs !== undefined ? formatElapsed(liveElapsedMs) : "运行中…"}
          </span>
        ) : step.status === "failed" ? (
          <span className="font-sans text-destructive">失败</span>
        ) : step.status === "cancelled" ? (
          <span className="font-sans">已取消</span>
        ) : step.elapsedMs !== undefined ? (
          <span>{formatElapsed(step.elapsedMs)}</span>
        ) : null}
        {hasOutputBlock &&
          (expanded ? (
            <ChevronDown className="size-3 opacity-60 transition-opacity group-hover/step:opacity-100" aria-hidden="true" />
          ) : (
            <ChevronRight className="size-3 opacity-45 transition-opacity group-hover/step:opacity-100" aria-hidden="true" />
          ))}
      </span>
    </>
  );

  return (
    <div className="relative pl-4">
      <span
        aria-hidden="true"
        className="absolute top-[5px] -left-[5.5px] flex size-[10px] items-center justify-center rounded-full bg-background"
      >
        {step.status === "running" ? (
          <Loader2 className="size-2.5 animate-spin text-accent" />
        ) : step.status === "failed" ? (
          <CircleAlert className="size-2.5 text-destructive" />
        ) : step.status === "cancelled" ? (
          <Circle className="size-2.5 text-muted-foreground" />
        ) : (
          <Check className="size-2.5 text-foreground/65" />
        )}
      </span>

      {hasOutputBlock ? (
        <button
          type="button"
          aria-expanded={expanded}
          onClick={() => setExpanded((v) => !v)}
          className="group/step flex w-full cursor-pointer items-baseline gap-1.5 py-0.5 text-left text-[13px] leading-snug transition-colors hover:text-foreground"
        >
          {headerContent}
        </button>
      ) : (
        <div className="flex w-full items-baseline gap-1.5 py-0.5 text-left text-[13px] leading-snug">
          {headerContent}
        </div>
      )}

      {todos && (
        <ul className="mt-1.5 space-y-1 text-[12.5px]">
          {todos.map((item, i) => {
            const done = item.status === "completed";
            const inProgress = item.status === "in_progress";
            return (
              <li key={`${item.content}-${i}`} className="flex items-start gap-1.5">
                {done ? (
                  <CheckCircle2 className="mt-0.5 size-3.5 shrink-0 text-foreground/65" aria-hidden="true" />
                ) : inProgress ? (
                  <Loader2 className="mt-0.5 size-3.5 shrink-0 animate-spin text-accent" aria-hidden="true" />
                ) : (
                  <Circle className="mt-0.5 size-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
                )}
                <span
                  className={cn(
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
      )}

      {expanded && step.sources?.length ? (
        <ul className="my-1.5 space-y-1.5 text-xs leading-relaxed">
          {step.sources.map((source, idx) => {
            const isPersonal = source.source_type === "personal";
            return (
              <li
                key={`${source.url || source.title}-${source.heading}-${idx}`}
                className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5 break-words"
              >
                {isPersonal && (
                  <span className="inline-flex shrink-0 items-center rounded border border-accent/25 bg-accent-soft px-1.5 py-px text-[10px] font-medium text-accent">
                    个人知识库{source.collection_name ? ` · ${source.collection_name}` : ""}
                  </span>
                )}
                {source.url ? (
                  <a
                    href={source.url}
                    target="_blank"
                    rel="noopener noreferrer"
                    className="text-foreground underline decoration-border underline-offset-2 hover:decoration-current"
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
                  <span className="text-[11px] text-muted-foreground">{source.license}</span>
                )}
              </li>
            );
          })}
        </ul>
      ) : expanded && detailText && (
        <div
          className={cn(
            "relative mt-1.5 mb-1 overflow-hidden rounded-xl border bg-card",
            step.status === "failed" ? "border-destructive/40 bg-destructive-subtle/40" : "border-border/80",
          )}
        >
          <div className="absolute top-1.5 right-1.5">
            <CopyButton text={detailText} label="复制输出" iconOnly />
          </div>
          <pre className="max-h-52 overflow-auto py-2.5 pr-9 pl-3 font-mono text-[12px] leading-relaxed whitespace-pre-wrap break-words text-foreground/90 thin-scrollbar">
            {isBash && target ? (
              <>
                <span className="select-all text-muted-foreground">$ {target}</span>
                {step.result?.trim() ? `\n${step.result.trim()}` : ""}
              </>
            ) : (
              detailText
            )}
          </pre>
        </div>
      )}

      {childSteps && childSteps.length > 0 && (
        <div className="mt-1.5 ml-1.5 space-y-1.5 border-l border-border/70 py-0.5">
          {childSteps.map((child) => (
            <ToolRailRow
              key={`${child.agent}:${child.parentCallId ?? ""}:${child.callId}`}
              step={child}
              now={now}
              defaultExpanded={child.status === "failed"}
            />
          ))}
        </div>
      )}
    </div>
  );
}

export const ToolExecutionLedger = memo(function ToolExecutionLedger({ steps }: { steps: ToolStep[] }) {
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

  const activeTarget = activeStep ? extractTargetSummary(activeStep.name, activeStep.args) : "";
  const activeVerb = activeStep ? getToolMeta(activeStep.name).runningVerb : "";

  return (
    <details className="disclosure my-1.5" open={open}>
      <summary
        onClick={(e) => {
          e.preventDefault();
          setOpen((v) => !v);
        }}
        className="group/trigger inline-flex max-w-full select-none items-center gap-2 rounded-lg py-1 text-left text-[13px] text-muted-foreground transition-colors hover:text-foreground"
      >
        {activeStep ? (
          <>
            <Loader2 className="size-3.5 shrink-0 animate-spin text-accent" aria-hidden="true" />
            <span className="shrink-0 font-medium text-foreground">{activeVerb}</span>
            {activeTarget && (
              <span className="truncate font-mono text-[12.5px] text-muted-foreground">
                {activeTarget}
              </span>
            )}
          </>
        ) : (
          <>
            <span className="font-medium text-foreground/85 group-hover/trigger:text-foreground">
              已调用 {steps.length} 个工具
            </span>
            {failedCount > 0 && (
              <span className="shrink-0 text-[12px] font-medium text-destructive">
                · {failedCount} 项失败
              </span>
            )}
            <span className="hidden truncate font-mono text-[12px] text-muted-foreground sm:inline">
              · {uniqueShortNames.slice(0, 3).join(", ")}
              {uniqueShortNames.length > 3 ? ` +${uniqueShortNames.length - 3}` : ""}
            </span>
            {totalElapsed > 0 && (
              <span className="shrink-0 font-mono text-[11.5px] tabular-nums text-muted-foreground">
                · {formatElapsed(totalElapsed)}
              </span>
            )}
          </>
        )}
        <ChevronRight
          className="disclosure-chevron size-3.5 shrink-0 text-muted-foreground"
          aria-hidden="true"
        />
      </summary>

      <div className="mt-1.5 ml-[6px] space-y-2 border-l border-border/80 py-0.5">
        {topLevel.map((step, index) => (
          <ToolRailRow
            key={`${step.agent}:${step.parentCallId ?? ""}:${step.callId}`}
            step={step}
            childSteps={childrenByParent.get(step.callId)}
            now={now}
            defaultExpanded={step.status === "failed" || (topLevel.length === 1 && index === 0)}
          />
        ))}
      </div>
    </details>
  );
});
