// ToolExecutionLedger.tsx 渲染工具调用时间线，统一呈现脱敏输入参数（含 edit_file Diff、write_file 预览、execute 终端卡）与执行结果。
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
import { formatElapsed, resolveLiveElapsedMs } from "@/lib/format";
import {
  extractTodosFromArgs,
  formatAgentLabel,
  type TodoEntry,
} from "@/lib/messageTimeline";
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
  webfetch: { shortName: "WebFetch", verb: "读取网页", icon: Globe },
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

function formatArgValue(value: unknown): string {
  if (typeof value === "string") return value;
  if (value === null || value === undefined) return String(value);
  if (typeof value === "number" || typeof value === "boolean") return String(value);
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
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
  if (name === "webfetch") return pickStringField(rawArgs, "url");
  if (name === "review") return pickStringField(rawArgs, "prompt", "url");
  if (name === "write_todos" && Array.isArray(rawArgs.todos)) {
    const todos = extractTodosFromArgs(rawArgs);
    if (todos) {
      const done = todos.filter((t) => t.status === "completed").length;
      return `${todos.length} 项任务（已完成 ${done}/${todos.length}）`;
    }
    return `${rawArgs.todos.length} 项任务`;
  }
  if (name === "task") {
    const kind = pickStringField(rawArgs, "subagent_type");
    const desc = pickStringField(rawArgs, "description");
    return kind && desc ? `[${kind}] ${desc}` : kind || desc;
  }
  const fallback = Object.values(rawArgs).find((v) => typeof v === "string" && v.trim());
  return typeof fallback === "string" ? fallback.trim() : "";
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
    <div className="rounded-xl bg-card/85 p-3 shadow-control dark:bg-card/60">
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

function SectionLabel({ children, copyText, copyLabel }: { children: string; copyText?: string; copyLabel?: string }) {
  return (
    <div className="mb-1 flex items-center justify-between gap-2">
      <span className="text-[10.5px] font-semibold tracking-wide text-muted-foreground">
        {children}
      </span>
      {copyText && <CopyButton text={copyText} label={copyLabel ?? "复制"} iconOnly />}
    </div>
  );
}

/** 渲染工具结构化输入参数区：针对 edit_file / write_file / execute / task / 通用工具提供专属视图。 */
function ToolArgsView({ step }: { step: ToolStep }) {
  const args = step.args;
  if (!args || Object.keys(args).length === 0) return null;

  if (step.name === "edit_file") {
    const filePath = pickStringField(args, "file_path", "path");
    const oldStr = typeof args.old_string === "string" ? args.old_string : undefined;
    const newStr = typeof args.new_string === "string" ? args.new_string : undefined;
    const replaceAll = Boolean(args.replace_all);
    const oldTrunc = Boolean(args.old_string_truncated);
    const newTrunc = Boolean(args.new_string_truncated);
    const copyDiff = [
      oldStr !== undefined ? oldStr.split("\n").map((l) => `- ${l}`).join("\n") : "",
      newStr !== undefined ? newStr.split("\n").map((l) => `+ ${l}`).join("\n") : "",
    ]
      .filter(Boolean)
      .join("\n");

    return (
      <div>
        <SectionLabel copyText={copyDiff || undefined} copyLabel="复制修改对比">
          输入参数
        </SectionLabel>
        <div className="overflow-hidden rounded-lg bg-card ring-1 ring-foreground/[0.06] dark:bg-black/20 dark:ring-white/[0.08]">
          {(filePath || replaceAll) && (
            <div className="flex flex-wrap items-center gap-2 border-b border-foreground/[0.05] bg-sidebar/70 px-2.5 py-1.5 text-[11px] dark:border-white/[0.06]">
              {filePath && <span className="font-mono text-foreground/90 break-all">{filePath}</span>}
              {replaceAll && (
                <Badge variant="secondary" className="px-1.5 py-px text-[10px]">
                  全部替换
                </Badge>
              )}
            </div>
          )}
          <div className="max-h-56 overflow-auto font-mono text-[11.5px] leading-relaxed thin-scrollbar">
            {oldStr !== undefined && (
              <div className="border-b border-foreground/[0.04] bg-destructive-subtle/60 px-2.5 py-1.5 text-destructive dark:bg-destructive-subtle/40">
                {oldStr.split("\n").map((line, i) => (
                  <div key={`old-${i}`} className="flex gap-2 whitespace-pre-wrap break-all">
                    <span className="select-none opacity-65">-</span>
                    <span>{line || " "}</span>
                  </div>
                ))}
                {oldTrunc && (
                  <div className="mt-1 text-[10.5px] italic opacity-75">…原内容过长已截断</div>
                )}
              </div>
            )}
            {newStr !== undefined && (
              <div className="bg-success-soft/65 px-2.5 py-1.5 text-success dark:bg-success-soft/40">
                {newStr.split("\n").map((line, i) => (
                  <div key={`new-${i}`} className="flex gap-2 whitespace-pre-wrap break-all">
                    <span className="select-none opacity-65">+</span>
                    <span>{line || " "}</span>
                  </div>
                ))}
                {newTrunc && (
                  <div className="mt-1 text-[10.5px] italic opacity-75">…新内容过长已截断</div>
                )}
              </div>
            )}
          </div>
        </div>
      </div>
    );
  }

  if (step.name === "write_file") {
    const filePath = pickStringField(args, "file_path", "path");
    const content = typeof args.content === "string" ? args.content : undefined;
    const truncated = Boolean(args.content_truncated);
    const bytes = typeof args.bytes === "number" ? args.bytes : undefined;
    const chars = typeof args.characters === "number" ? args.characters : undefined;

    return (
      <div>
        <SectionLabel copyText={content} copyLabel="复制写入内容">
          输入参数
        </SectionLabel>
        <div className="overflow-hidden rounded-lg bg-card ring-1 ring-foreground/[0.06] dark:bg-black/20 dark:ring-white/[0.08]">
          <div className="flex flex-wrap items-center gap-2 border-b border-foreground/[0.05] bg-sidebar/70 px-2.5 py-1.5 text-[11px] dark:border-white/[0.06]">
            {filePath && <span className="font-mono text-foreground/90 break-all">{filePath}</span>}
            {chars !== undefined && (
              <span className="text-muted-foreground tabular-nums">{chars} 字符</span>
            )}
            {bytes !== undefined && (
              <span className="text-muted-foreground tabular-nums">{formatBytes(bytes)}</span>
            )}
          </div>
          {content !== undefined && (
            <pre className="max-h-52 overflow-auto px-3 py-2 font-mono text-[11.5px] leading-relaxed whitespace-pre-wrap break-words text-foreground/90 thin-scrollbar">
              {content}
              {truncated && (
                <span className="mt-1 block text-[10.5px] italic text-muted-foreground">
                  …内容已截断，完整内容请查看工作区文件
                </span>
              )}
            </pre>
          )}
        </div>
      </div>
    );
  }

  if (step.name === "task") {
    const subagent = pickStringField(args, "subagent_type");
    const description = pickStringField(args, "description");
    return (
      <div>
        <SectionLabel copyText={description || undefined} copyLabel="复制委派说明">
          委派任务
        </SectionLabel>
        <div className="space-y-1.5 rounded-lg bg-card px-3 py-2 text-[12px] ring-1 ring-foreground/[0.06] dark:bg-black/20 dark:ring-white/[0.08]">
          {subagent && <AgentRoleBadge agent={subagent} />}
          {description && (
            <p className="max-h-40 overflow-auto leading-relaxed whitespace-pre-wrap break-words text-foreground/90 thin-scrollbar">
              {description}
            </p>
          )}
        </div>
      </div>
    );
  }

  const entries = Object.entries(args).filter(
    ([key, val]) => !key.endsWith("_truncated") && val !== undefined && val !== "",
  );
  if (entries.length === 0) return null;

  const isCompactChipTool = [
    "read_file",
    "grep",
    "glob",
    "ls",
    "delete",
    "web_search",
    "search_knowledge",
    "webfetch",
  ].includes(step.name);

  if (isCompactChipTool) {
    return (
      <div>
        <SectionLabel>输入参数</SectionLabel>
        <div className="flex flex-wrap gap-1.5">
          {entries.map(([key, value]) => (
            <div
              key={key}
              className="inline-flex max-w-full items-start gap-1.5 rounded-lg bg-card px-2 py-1 text-[11.5px] ring-1 ring-foreground/[0.06] dark:bg-black/20 dark:ring-white/[0.08]"
            >
              <span className="shrink-0 font-mono text-muted-foreground">{key}</span>
              <span className="min-w-0 break-all font-mono text-foreground/90">
                {formatArgValue(value)}
              </span>
            </div>
          ))}
        </div>
      </div>
    );
  }

  return (
    <div>
      <SectionLabel copyText={JSON.stringify(args, null, 2)} copyLabel="复制参数 JSON">
        输入参数
      </SectionLabel>
      <dl className="divide-y divide-foreground/[0.05] overflow-hidden rounded-lg bg-card ring-1 ring-foreground/[0.06] dark:divide-white/[0.06] dark:bg-black/20 dark:ring-white/[0.08]">
        {entries.map(([key, value]) => {
          const text = formatArgValue(value);
          const multiline = text.includes("\n") || text.length > 80;
          return (
            <div
              key={key}
              className={cn(
                "px-2.5 py-1.5 text-[11.5px]",
                multiline ? "space-y-1" : "flex items-baseline gap-2",
              )}
            >
              <dt className="shrink-0 font-mono font-medium text-muted-foreground">{key}</dt>
              <dd className="min-w-0 flex-1 overflow-auto font-mono leading-relaxed whitespace-pre-wrap break-words text-foreground/90 thin-scrollbar">
                {text}
              </dd>
            </div>
          );
        })}
      </dl>
    </div>
  );
}

function StepStatusNode({ status }: { status: ToolStep["status"] }) {
  if (status === "running") {
    return (
      <span
        aria-hidden="true"
        className="flex size-4.5 shrink-0 items-center justify-center rounded-full bg-accent-soft text-accent"
      >
        <Loader2 className="size-2.5 animate-spin" />
      </span>
    );
  }
  if (status === "failed") {
    return (
      <span
        aria-hidden="true"
        className="flex size-4.5 shrink-0 items-center justify-center rounded-full bg-destructive-subtle text-destructive"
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
  const todos = step.name === "write_todos" ? extractTodosFromArgs(step.args) : null;
  const isBash = step.name === "execute";
  const hasArgs = Boolean(step.args && Object.keys(step.args).length > 0);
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
  const displayResult = isBash ? resultText : `${exitPrefix}${resultText}`;
  const hasInspectableDetail = Boolean(
    hasSources || hasArgs || todos || (isBash && (target || displayResult)) || displayResult,
  );
  const [expanded, setExpanded] = useState(
    (defaultExpanded || hasSources) && hasInspectableDetail,
  );

  useEffect(() => {
    if ((step.status === "failed" || hasSources) && hasInspectableDetail) {
      setExpanded(true);
    }
  }, [step.status, hasSources, hasInspectableDetail]);

  const liveElapsedMs = resolveLiveElapsedMs(
    step.status === "running",
    now,
    step.startedAt,
    step.elapsedMs,
  );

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
        {hasInspectableDetail &&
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
        {!isLast && (
          <span
            aria-hidden="true"
            className="mt-1 w-px flex-1 bg-foreground/[0.08] dark:bg-white/[0.09]"
          />
        )}
      </div>

      <div className={cn("min-w-0 flex-1", !isLast && "pb-3")}>
        {hasInspectableDetail ? (
          <Collapsible open={expanded} onOpenChange={setExpanded}>
            <CollapsibleTrigger className="group/step -mx-1.5 flex w-[calc(100%+0.75rem)] cursor-pointer items-center gap-1.5 rounded-lg px-1.5 py-0.5 text-left text-[13px] leading-snug transition-colors hover:bg-muted/60">
              {headerContent}
            </CollapsibleTrigger>

            <CollapsibleContent forceMount className="mt-2 space-y-2.5 data-[state=closed]:hidden">
              {todos ? (
                <TodoProgressList todos={todos} />
              ) : isBash ? (
                <div className="overflow-hidden rounded-lg bg-card ring-1 ring-foreground/[0.06] dark:bg-black/25 dark:ring-white/[0.08]">
                  {target && (
                    <div className="flex items-start gap-2 border-b border-foreground/[0.05] bg-sidebar/75 px-3 py-2 dark:border-white/[0.06]">
                      <span className="select-none font-mono text-[11.5px] text-primary">$</span>
                      <pre className="min-w-0 flex-1 overflow-auto font-mono text-[11.5px] leading-relaxed whitespace-pre-wrap break-all text-foreground thin-scrollbar">
                        {target}
                      </pre>
                      {step.exitCode !== undefined && (
                        <Badge
                          variant={step.exitCode === 0 ? "success" : "destructive"}
                          className="shrink-0 font-mono text-[10px]"
                        >
                          exit {step.exitCode}
                        </Badge>
                      )}
                      <CopyButton text={target} label="复制命令" iconOnly />
                    </div>
                  )}
                  {displayResult && (
                    <div
                      className={cn(
                        "relative px-3 py-2",
                        step.status === "failed" && "bg-destructive-subtle/50",
                      )}
                    >
                      <div className="absolute top-1.5 right-1.5">
                        <CopyButton text={displayResult} label="复制输出" iconOnly />
                      </div>
                      <pre className="max-h-56 overflow-auto pr-8 font-mono text-[11.5px] leading-relaxed whitespace-pre-wrap break-words text-foreground/90 thin-scrollbar">
                        {displayResult}
                      </pre>
                    </div>
                  )}
                </div>
              ) : (
                <>
                  <ToolArgsView step={step} />

                  {step.sources?.length ? (
                    <div>
                      <SectionLabel>检索来源</SectionLabel>
                      <ul className="divide-y divide-foreground/[0.05] rounded-lg bg-card px-2.5 ring-1 ring-foreground/[0.06] dark:divide-white/[0.06] dark:bg-black/20 dark:ring-white/[0.08]">
                        {step.sources.map((source, idx) => {
                          const isPersonal = source.source_type === "personal";
                          return (
                            <li
                              key={`${source.url || source.title}-${source.heading}-${idx}`}
                              className="flex flex-wrap items-center gap-x-2 gap-y-1 py-1.5 text-xs leading-snug"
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
                    </div>
                  ) : (
                    displayResult && (
                      <div>
                        <SectionLabel copyText={displayResult} copyLabel="复制输出">
                          执行结果
                        </SectionLabel>
                        <div
                          className={cn(
                            "overflow-hidden rounded-lg bg-foreground/[0.03] px-3 py-2 dark:bg-white/[0.035]",
                            step.status === "failed" && "bg-destructive-subtle/55",
                          )}
                        >
                          <pre className="max-h-52 overflow-auto font-mono text-[11.5px] leading-relaxed whitespace-pre-wrap break-words text-foreground/90 thin-scrollbar">
                            {displayResult}
                          </pre>
                        </div>
                      </div>
                    )
                  )}
                </>
              )}
            </CollapsibleContent>
          </Collapsible>
        ) : (
          <div className="flex w-full items-center gap-1.5 py-0.5 text-left text-[13px] leading-snug">
            {headerContent}
          </div>
        )}

        {childSteps && childSteps.length > 0 && (
          <div className="mt-2 border-l-2 border-foreground/[0.08] pl-3 dark:border-white/[0.08]">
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
    <Collapsible open={open} onOpenChange={setOpen} className="my-1">
      <CollapsibleTrigger
        className={cn(
          "group/ledger flex max-w-full cursor-pointer select-none items-center gap-2 rounded-xl px-2.5 py-1.5 text-left text-[13px] text-muted-foreground transition-colors duration-150 ease-out",
          hasRunning
            ? "w-full bg-accent-soft/50 text-foreground"
            : hasFailed
              ? "w-full bg-destructive-subtle/45 text-foreground hover:bg-destructive-subtle/65"
              : open
                ? "w-full bg-muted/45 text-foreground hover:bg-muted/65 dark:bg-white/[0.035]"
                : "-mx-2.5 inline-flex bg-transparent hover:bg-foreground/[0.04] hover:text-foreground dark:hover:bg-white/[0.05]",
        )}
      >
        {activeStep ? (
          <>
            <Loader2 className="size-3.5 shrink-0 animate-spin text-accent" aria-hidden="true" />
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
            {hasFailed ? (
              <CircleAlert className="size-3.5 shrink-0 text-destructive" aria-hidden="true" />
            ) : (
              <Check className="size-3.5 shrink-0 stroke-[2.25] text-success" aria-hidden="true" />
            )}
            <span className="shrink-0 font-medium text-foreground/85 transition-colors group-hover/ledger:text-foreground">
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
            <span className="hidden min-w-0 truncate font-mono text-[11.5px] text-muted-foreground/85 sm:inline">
              {uniqueShortNames.slice(0, 3).join(" · ")}
              {uniqueShortNames.length > 3 ? ` +${uniqueShortNames.length - 3}` : ""}
            </span>
          </>
        )}

        <span className={cn("flex shrink-0 items-center gap-1.5", (open || hasRunning || hasFailed) && "ml-auto")}>
          {!activeStep && totalElapsed > 0 && (
            <span className="font-mono text-[11px] tabular-nums text-muted-foreground/80">
              {formatElapsed(totalElapsed)}
            </span>
          )}
          <ChevronRight
            className={cn(
              "size-3.5 shrink-0 text-muted-foreground/70 transition-transform duration-150 ease-out group-hover/ledger:text-foreground",
              open && "rotate-90",
            )}
            aria-hidden="true"
          />
        </span>
      </CollapsibleTrigger>

      <CollapsibleContent
        forceMount
        className="mt-1.5 rounded-xl bg-muted/35 px-3.5 py-2.5 data-[state=closed]:hidden dark:bg-white/[0.025]"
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
