// ChatHeader.tsx 渲染极简对话顶部栏：仅保留导航、对话标题、主题切换与工作区产物面板入口。
import { memo } from "react";
import {
  Menu,
  Moon,
  PanelLeftOpen,
  PanelRightClose,
  PanelRightOpen,
  SquarePen,
  Sun,
} from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { useTheme } from "@/hooks/useTheme";
import { cn } from "@/lib/utils";

interface ChatHeaderProps {
  title: string;
  hasMessages: boolean;
  streaming: boolean;
  workspaceCount: number;
  hasNewFiles: boolean;
  sidebarOpen: boolean;
  workspaceOpen: boolean;
  onOpenMobileSidebar: () => void;
  onOpenDesktopSidebar: () => void;
  onCreateConversation: () => void;
  onToggleWorkspace: () => void;
}

/** 顶部极简导航栏：将模型与画布等创作控制交还输入框，避免窄分屏下挤压对话标题。 */
export const ChatHeader = memo(function ChatHeader({
  title,
  hasMessages,
  streaming,
  workspaceCount,
  hasNewFiles,
  sidebarOpen,
  workspaceOpen,
  onOpenMobileSidebar,
  onOpenDesktopSidebar,
  onCreateConversation,
  onToggleWorkspace,
}: ChatHeaderProps) {
  const { isDark, setTheme } = useTheme();

  return (
    <header
      className={cn(
        "flex h-13 shrink-0 items-center justify-between gap-3 bg-background/90 px-3 backdrop-blur-md sm:px-5",
        hasMessages && "border-b border-foreground/[0.05] dark:border-white/[0.06]",
      )}
    >
      <div className="flex min-w-0 items-center gap-1.5">
        <Button
          type="button"
          variant="ghost"
          size="icon-sm"
          aria-label="打开对话列表"
          onClick={onOpenMobileSidebar}
          className="text-muted-foreground hover:text-foreground lg:hidden"
        >
          <Menu className="size-4" aria-hidden="true" />
        </Button>

        {!sidebarOpen && (
          <div className="hidden items-center gap-1 lg:flex">
            <Tooltip>
              <TooltipTrigger asChild>
                <Button
                  type="button"
                  variant="ghost"
                  size="icon-sm"
                  aria-label="展开侧边栏"
                  onClick={onOpenDesktopSidebar}
                  className="text-muted-foreground hover:text-foreground"
                >
                  <PanelLeftOpen className="size-4" aria-hidden="true" />
                </Button>
              </TooltipTrigger>
              <TooltipContent>展开侧边栏</TooltipContent>
            </Tooltip>
            <Tooltip>
              <TooltipTrigger asChild>
                <Button
                  type="button"
                  variant="ghost"
                  size="icon-sm"
                  aria-label="新建对话"
                  onClick={onCreateConversation}
                  className="text-muted-foreground hover:text-foreground"
                >
                  <SquarePen className="size-4" aria-hidden="true" />
                </Button>
              </TooltipTrigger>
              <TooltipContent>新建对话</TooltipContent>
            </Tooltip>
          </div>
        )}

        <div className="flex min-w-0 items-center gap-2 pl-1">
          {hasMessages && (
            <h1
              title={title}
              className="truncate text-[14px] font-medium tracking-[-0.01em] text-foreground"
            >
              {title}
            </h1>
          )}

          {streaming && (
            <Badge role="status" variant="accent" className="shrink-0 gap-1.5 rounded-full px-2.5">
              <span className="size-1.5 animate-pulse rounded-full bg-primary" aria-hidden="true" />
              <span>研习中…</span>
            </Badge>
          )}
        </div>
      </div>

      <div className="flex shrink-0 items-center gap-1">
        <Tooltip>
          <TooltipTrigger asChild>
            <Button
              type="button"
              variant="ghost"
              size="icon-sm"
              aria-label={isDark ? "切换到浅色模式" : "切换到深色模式"}
              onClick={() => setTheme(isDark ? "light" : "dark")}
              className="text-muted-foreground hover:text-foreground"
            >
              {isDark ? (
                <Sun className="size-4" aria-hidden="true" />
              ) : (
                <Moon className="size-4" aria-hidden="true" />
              )}
            </Button>
          </TooltipTrigger>
          <TooltipContent>{isDark ? "切换到浅色模式" : "切换到深色模式"}</TooltipContent>
        </Tooltip>

        <Button
          type="button"
          variant={workspaceOpen ? "secondary" : "ghost"}
          size="sm"
          onClick={onToggleWorkspace}
          aria-pressed={workspaceOpen}
          aria-label={workspaceOpen ? "收起工作区产物面板" : "展开工作区产物面板"}
          className={cn(
            "relative gap-1.5 rounded-xl px-2.5",
            workspaceOpen
              ? "bg-accent-soft text-accent hover:bg-accent-soft/90"
              : "text-muted-foreground hover:text-foreground",
          )}
        >
          {workspaceOpen ? (
            <PanelRightClose className="size-4" aria-hidden="true" />
          ) : (
            <PanelRightOpen className="size-4" aria-hidden="true" />
          )}
          <span className="hidden sm:inline">产物</span>
          {workspaceCount > 0 && (
            <Badge
              variant={workspaceOpen ? "default" : "secondary"}
              className="h-4 min-w-4 justify-center px-1 font-mono text-[10px] tabular-nums"
            >
              {workspaceCount}
            </Badge>
          )}
          {hasNewFiles && !workspaceOpen && (
            <span
              className="size-1.5 rounded-full bg-primary"
              aria-label="有新生成的工作区文件"
            />
          )}
        </Button>
      </div>
    </header>
  );
});
