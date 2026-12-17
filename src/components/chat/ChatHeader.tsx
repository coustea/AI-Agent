import { memo } from "react";
import {
  Loader2,
  Menu,
  Moon,
  PanelLeftOpen,
  PanelRightClose,
  PanelRightOpen,
  Shuffle,
  SquarePen,
  Sun,
} from "lucide-react";

import { ContextUsageBadge } from "@/components/chat/ContextUsageBadge";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import type { ContextBreakdown } from "@/types/api";

interface ChatHeaderProps {
  title: string;
  hasMessages: boolean;
  streaming: boolean;
  contextTokens: number;
  contextWindow: number;
  contextBreakdown?: ContextBreakdown | null;
  workspaceCount: number;
  hasNewFiles: boolean;
  modelName: string;
  modelProvider: string;
  modelCount: number;
  modelLoading: boolean;
  modelSwitching: boolean;
  modelError: string | null;
  sidebarOpen: boolean;
  workspaceOpen: boolean;
  isDark: boolean;
  onToggleTheme: () => void;
  onOpenMobileSidebar: () => void;
  onOpenDesktopSidebar: () => void;
  onCreateConversation: () => void;
  onToggleWorkspace: () => void;
  onRandomModel: () => void;
  onReloadModels: () => void;
}

export const ChatHeader = memo(function ChatHeader({
  title,
  hasMessages,
  streaming,
  contextTokens,
  contextWindow,
  contextBreakdown,
  workspaceCount,
  hasNewFiles,
  modelName,
  modelProvider,
  modelCount,
  modelLoading,
  modelSwitching,
  modelError,
  sidebarOpen,
  workspaceOpen,
  isDark,
  onToggleTheme,
  onOpenMobileSidebar,
  onOpenDesktopSidebar,
  onCreateConversation,
  onToggleWorkspace,
  onRandomModel,
  onReloadModels,
}: ChatHeaderProps) {
  const displayTitle = hasMessages ? title : "新对话";
  const modelBusy = modelLoading || modelSwitching;
  const modelTitle = modelError
    ? `模型目录不可用：${modelError}。点击重试`
    : modelLoading
      ? "正在加载模型目录"
      : modelSwitching
        ? "正在切换模型…"
        : streaming
          ? "生成结束前不能切换模型"
          : modelCount < 2
            ? "当前只有一个可用模型"
            : `当前模型：${modelProvider || "未知厂商"} · ${modelName}\n点击随机切换到其他可用模型`;
  const visibleModelName =
    modelName || (modelLoading ? "加载模型…" : modelError ? "模型目录不可用" : "无可用模型");

  return (
    <header className="flex h-12 shrink-0 items-center justify-between gap-3 border-b border-border/60 bg-background/85 px-3 backdrop-blur-md sm:px-5">
      <div className="flex min-w-0 items-center gap-1.5">
        <Button
          type="button"
          variant="ghost"
          size="icon"
          aria-label="打开对话列表"
          onClick={onOpenMobileSidebar}
          className="size-8 text-muted-foreground hover:text-foreground lg:hidden"
        >
          <Menu className="size-4" aria-hidden="true" />
        </Button>

        {!sidebarOpen && (
          <div className="hidden items-center gap-1 lg:flex">
            <Button
              type="button"
              variant="ghost"
              size="icon"
              aria-label="展开侧边栏"
              onClick={onOpenDesktopSidebar}
              className="size-8 text-muted-foreground hover:text-foreground"
            >
              <PanelLeftOpen className="size-4" aria-hidden="true" />
            </Button>
            <Button
              type="button"
              variant="ghost"
              size="icon"
              aria-label="新建对话"
              onClick={onCreateConversation}
              className="size-8 text-muted-foreground hover:text-foreground"
            >
              <SquarePen className="size-4" aria-hidden="true" />
            </Button>
          </div>
        )}

        <div className="flex min-w-0 items-center gap-2 pl-1">
          <h1
            title={displayTitle}
            className="truncate text-[14px] font-medium tracking-[-0.01em] text-foreground"
          >
            {displayTitle}
          </h1>

          {streaming && (
            <span
              role="status"
              className="inline-flex shrink-0 items-center gap-1.5 rounded-full bg-accent-soft px-2.5 py-0.5 text-[11px] font-medium text-accent"
            >
              <Loader2 className="size-3 animate-spin" aria-hidden="true" />
              <span>研习中…</span>
            </span>
          )}
        </div>
      </div>

      <div className="flex shrink-0 items-center gap-1">
        <Button
          type="button"
          variant="ghost"
          size="sm"
          onClick={modelError ? onReloadModels : onRandomModel}
          disabled={streaming || modelBusy || (!modelError && modelCount < 2)}
          aria-label={modelError ? "重试加载模型目录" : "随机切换模型"}
          title={modelTitle}
          className="h-8 max-w-[44vw] gap-1.5 rounded-lg px-2 text-xs font-medium text-muted-foreground hover:text-foreground md:max-w-[28rem]"
        >
          {modelBusy ? (
            <Loader2 className="size-3.5 shrink-0 animate-spin" aria-hidden="true" />
          ) : (
            <Shuffle className="size-3.5 shrink-0" aria-hidden="true" />
          )}
          {modelProvider && (
            <span className="shrink-0 font-semibold uppercase tracking-[0.04em] text-accent">
              {modelProvider}
            </span>
          )}
          <span className="min-w-0 truncate">{visibleModelName}</span>
        </Button>

        <Button
          type="button"
          variant="ghost"
          size="icon"
          aria-label={isDark ? "切换到浅色模式" : "切换到深色模式"}
          title={isDark ? "切换到浅色模式" : "切换到深色模式"}
          onClick={onToggleTheme}
          className="size-8 text-muted-foreground hover:text-foreground"
        >
          {isDark ? (
            <Sun className="size-3.5" aria-hidden="true" />
          ) : (
            <Moon className="size-3.5" aria-hidden="true" />
          )}
        </Button>

        <ContextUsageBadge
          tokens={contextTokens}
          windowSize={contextWindow}
          breakdown={contextBreakdown}
        />

        <Button
          type="button"
          variant={workspaceOpen ? "secondary" : "ghost"}
          size="sm"
          onClick={onToggleWorkspace}
          aria-pressed={workspaceOpen}
          aria-label={workspaceOpen ? "收起工作区产物面板" : "展开工作区产物面板"}
          className={cn(
            "relative h-8 gap-1.5 rounded-lg px-2.5 text-xs font-medium",
            workspaceOpen
              ? "bg-accent-soft text-accent"
              : "text-muted-foreground hover:text-foreground",
          )}
        >
          {workspaceOpen ? (
            <PanelRightClose className="size-3.5" aria-hidden="true" />
          ) : (
            <PanelRightOpen className="size-3.5" aria-hidden="true" />
          )}
          <span className="hidden sm:inline">产物</span>
          {workspaceCount > 0 && (
            <span className="inline-flex h-4 min-w-4 items-center justify-center rounded-md bg-background/85 px-1 font-mono text-[10px] tabular-nums text-foreground ring-1 ring-border">
              {workspaceCount}
            </span>
          )}
          {hasNewFiles && !workspaceOpen && (
            <span
              className="size-1.5 rounded-full bg-accent"
              aria-label="有新生成的工作区文件"
            />
          )}
        </Button>
      </div>
    </header>
  );
});
