import { memo, useMemo, useState, type FormEvent } from "react";
import { isAfter, isToday, isValid, isYesterday, parseISO, startOfToday, subDays } from "date-fns";
import {
  BookOpen,
  Brain,
  Check,
  ChevronsUpDown,
  Loader2,
  LogOut,
  Monitor,
  Moon,
  MoreHorizontal,
  PanelLeftClose,
  Pencil,
  Plus,
  Search,
  Sun,
  Trash2,
  X,
} from "lucide-react";

import { BrandMark } from "@/components/BrandMark";
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { Avatar, AvatarFallback } from "@/components/ui/avatar";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { ScrollArea } from "@/components/ui/scroll-area";
import { Separator } from "@/components/ui/separator";
import { Skeleton } from "@/components/ui/skeleton";
import { useTheme, type ThemePreference } from "@/hooks/useTheme";
import { cn } from "@/lib/utils";
import type { Conversation, User } from "@/types/api";

interface ConversationSidebarProps {
  user: User;
  conversations: Conversation[];
  loading: boolean;
  activeId: string | null;
  onSelect: (id: string) => void;
  onCreate: () => void;
  onRename: (id: string, title: string) => Promise<boolean>;
  onDelete: (id: string) => Promise<void>;
  onOpenProfile: () => void;
  onOpenKnowledge: () => void;
  onLogout: () => void;
  onCollapseDesktop?: () => void;
  onCloseMobile?: () => void;
}

interface ConversationGroup {
  label: string;
  items: Conversation[];
}

function groupConversations(items: Conversation[]): ConversationGroup[] {
  const weekBoundary = subDays(startOfToday(), 6);
  const today: Conversation[] = [];
  const yesterday: Conversation[] = [];
  const week: Conversation[] = [];
  const earlier: Conversation[] = [];

  for (const item of items) {
    const parsed = parseISO(item.updated_at);
    if (!isValid(parsed) || isToday(parsed)) {
      today.push(item);
    } else if (isYesterday(parsed)) {
      yesterday.push(item);
    } else if (isAfter(parsed, weekBoundary)) {
      week.push(item);
    } else {
      earlier.push(item);
    }
  }

  return [
    { label: "今天", items: today },
    { label: "昨天", items: yesterday },
    { label: "最近 7 天", items: week },
    { label: "更早", items: earlier },
  ].filter((g) => g.items.length > 0);
}

export const ConversationSidebar = memo(function ConversationSidebar({
  user,
  conversations,
  loading,
  activeId,
  onSelect,
  onCreate,
  onRename,
  onDelete,
  onOpenProfile,
  onOpenKnowledge,
  onLogout,
  onCollapseDesktop,
  onCloseMobile,
}: ConversationSidebarProps) {
  const { theme, setTheme } = useTheme();
  const [query, setQuery] = useState("");
  const [renaming, setRenaming] = useState<Conversation | null>(null);
  const [renameValue, setRenameValue] = useState("");
  const [renameSaving, setRenameSaving] = useState(false);
  const [deleting, setDeleting] = useState<Conversation | null>(null);
  const [deleteBusy, setDeleteBusy] = useState(false);

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return conversations;
    return conversations.filter((c) => (c.title || "新对话").toLowerCase().includes(q));
  }, [conversations, query]);

  const groups = useMemo(() => groupConversations(filtered), [filtered]);

  const openRename = (conv: Conversation) => {
    setRenaming(conv);
    setRenameValue(conv.title || "");
  };

  const submitRename = async (e: FormEvent) => {
    e.preventDefault();
    if (!renaming || !renameValue.trim()) return;
    setRenameSaving(true);
    try {
      const ok = await onRename(renaming.id, renameValue.trim());
      if (ok) setRenaming(null);
    } finally {
      setRenameSaving(false);
    }
  };

  const confirmDelete = async () => {
    if (!deleting) return;
    setDeleteBusy(true);
    try {
      await onDelete(deleting.id);
      setDeleting(null);
    } finally {
      setDeleteBusy(false);
    }
  };

  const initial = (user.username || user.email || "U").slice(0, 1).toUpperCase();

  return (
    <aside className="flex h-full w-full flex-col bg-sidebar text-foreground">
      {/* 顶部品牌与侧栏折叠 */}
      <div className="flex h-13 shrink-0 items-center justify-between px-3">
        <div className="flex items-center gap-2 pl-1">
          <BrandMark className="size-4.5 shrink-0 text-primary" />
          <span
            translate="no"
            className="font-serif text-[17px] font-medium tracking-[-0.02em] text-foreground"
          >
            Mentorly
          </span>
        </div>

        {onCollapseDesktop && (
          <Button
            type="button"
            variant="ghost"
            size="icon-xs"
            onClick={onCollapseDesktop}
            aria-label="收起侧边栏"
            className="hidden text-muted-foreground hover:text-foreground lg:inline-flex"
          >
            <PanelLeftClose className="size-4" aria-hidden="true" />
          </Button>
        )}

        {onCloseMobile && (
          <Button
            type="button"
            variant="ghost"
            size="icon-xs"
            onClick={onCloseMobile}
            aria-label="关闭侧边栏"
            className="text-muted-foreground hover:text-foreground"
          >
            <X className="size-4" aria-hidden="true" />
          </Button>
        )}
      </div>

      {/* Claude 风格主导航：新建对话 + 个人知识库 + 学习画像 */}
      <div className="shrink-0 space-y-1 px-2.5 pb-2.5">
        <Button
          type="button"
          variant="ghost"
          onClick={onCreate}
          className="h-9 w-full justify-start gap-2.5 rounded-xl px-2.5 text-[13.5px] font-medium text-foreground hover:bg-muted"
        >
          <span className="flex size-5 items-center justify-center rounded-full bg-primary text-primary-foreground">
            <Plus className="size-3.5 stroke-[2.4]" aria-hidden="true" />
          </span>
          <span>新建对话</span>
        </Button>

        <Button
          type="button"
          variant="ghost"
          onClick={onOpenKnowledge}
          className="h-8.5 w-full justify-start gap-2.5 rounded-lg px-2.5 text-[13px] font-normal text-muted-foreground hover:bg-muted hover:text-foreground"
        >
          <BookOpen className="size-4 shrink-0" aria-hidden="true" />
          <span className="truncate">个人知识库</span>
        </Button>

        <Button
          type="button"
          variant="ghost"
          onClick={onOpenProfile}
          className="h-8.5 w-full justify-start gap-2.5 rounded-lg px-2.5 text-[13px] font-normal text-muted-foreground hover:bg-muted hover:text-foreground"
        >
          <Brain className="size-4 shrink-0" aria-hidden="true" />
          <span className="truncate">学习画像</span>
        </Button>

        {conversations.length > 0 && (
          <div className="relative pt-1.5">
            <Search
              className="pointer-events-none absolute top-[calc(50%+3px)] left-2.5 size-3.5 -translate-y-1/2 text-muted-foreground"
              aria-hidden="true"
            />
            <Input
              type="search"
              name="conversation-search"
              autoComplete="off"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="搜索历史对话…"
              aria-label="搜索历史对话"
              className="h-8 rounded-lg border-transparent bg-muted/75 pr-7 pl-8 text-xs shadow-none focus-visible:border-border focus-visible:bg-card"
            />
            {query && (
              <button
                type="button"
                aria-label="清空搜索"
                onClick={() => setQuery("")}
                className="absolute top-[calc(50%+3px)] right-2 -translate-y-1/2 cursor-pointer text-muted-foreground hover:text-foreground"
              >
                <X className="size-3" aria-hidden="true" />
              </button>
            )}
          </div>
        )}
      </div>

      {/* 按时间分组的会话列表 */}
      <ScrollArea className="min-h-0 flex-1">
        <nav aria-label="会话历史" className="px-2 pb-4">
          {loading ? (
            <div className="space-y-1.5 px-1 pt-2">
              <Skeleton className="h-8 w-full" />
              <Skeleton className="h-8 w-full" />
              <Skeleton className="h-8 w-4/5" />
            </div>
          ) : conversations.length === 0 ? (
            <div className="px-3 py-10 text-center text-xs leading-relaxed text-muted-foreground">
              暂无历史对话，在右侧直接提问即可自动创建会话。
            </div>
          ) : groups.length === 0 ? (
            <div className="px-3 py-8 text-center text-xs text-muted-foreground">
              未找到匹配「{query}」的对话
            </div>
          ) : (
            <div className="space-y-4">
              {groups.map((group) => (
                <div key={group.label}>
                  <div className="px-2.5 pb-1 text-[11px] font-medium text-muted-foreground">
                    {group.label}
                  </div>
                  <ul className="space-y-0.5">
                    {group.items.map((conv) => {
                      const isActive = conv.id === activeId;
                      return (
                        <li key={conv.id} className="group relative flex items-center">
                          <button
                            type="button"
                            aria-current={isActive ? "true" : undefined}
                            onClick={() => onSelect(conv.id)}
                            className={cn(
                              "flex min-w-0 flex-1 cursor-pointer items-center rounded-lg px-2.5 py-2 pr-8 text-left text-[13px] transition-colors",
                              isActive
                                ? "bg-muted font-medium text-foreground"
                                : "text-muted-foreground hover:bg-muted/65 hover:text-foreground",
                            )}
                          >
                            <span className="flex min-w-0 flex-1 items-center gap-1.5">
                              {conv.active_run && (
                                <Loader2
                                  className="size-3.5 shrink-0 animate-spin text-primary"
                                  aria-label="正在生成"
                                />
                              )}
                              <span className="min-w-0 flex-1 truncate">
                                {conv.title || "新对话"}
                              </span>
                            </span>
                          </button>

                          <DropdownMenu>
                            <DropdownMenuTrigger asChild>
                              <button
                                type="button"
                                aria-label={`会话 ${conv.title || "新对话"} 的更多操作`}
                                className={cn(
                                  "hover-reveal absolute right-1.5 flex size-6 cursor-pointer items-center justify-center rounded-md text-muted-foreground hover:bg-card hover:text-foreground focus-visible:opacity-100",
                                  isActive && "opacity-75",
                                )}
                              >
                                <MoreHorizontal className="size-3.5" aria-hidden="true" />
                              </button>
                            </DropdownMenuTrigger>
                            <DropdownMenuContent align="end" className="w-36">
                              <DropdownMenuItem onSelect={() => openRename(conv)}>
                                <Pencil className="mr-2 size-3.5" aria-hidden="true" />
                                重命名
                              </DropdownMenuItem>
                              <DropdownMenuItem
                                onSelect={() => setDeleting(conv)}
                                className="text-destructive focus:text-destructive"
                              >
                                <Trash2 className="mr-2 size-3.5" aria-hidden="true" />
                                删除对话
                              </DropdownMenuItem>
                            </DropdownMenuContent>
                          </DropdownMenu>
                        </li>
                      );
                    })}
                  </ul>
                </div>
              ))}
            </div>
          )}
        </nav>
      </ScrollArea>

      <Separator className="opacity-70" />

      {/* 底部用户与外观菜单 */}
      <div className="shrink-0 p-2.5">
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <Button
              type="button"
              variant="ghost"
              className="h-auto w-full justify-start gap-2.5 rounded-xl px-2 py-1.5 text-left hover:bg-muted"
            >
              <Avatar className="size-7">
                <AvatarFallback className="bg-foreground text-xs font-medium text-background">
                  {initial}
                </AvatarFallback>
              </Avatar>
              <div className="min-w-0 flex-1">
                <div className="truncate text-xs font-medium text-foreground">
                  {user.username || "学习者"}
                </div>
                <div className="truncate text-[11px] font-normal text-muted-foreground">
                  {user.email}
                </div>
              </div>
              <ChevronsUpDown className="size-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
            </Button>
          </DropdownMenuTrigger>

          <DropdownMenuContent side="top" align="start" className="w-56">
            <DropdownMenuLabel>外观主题</DropdownMenuLabel>
            <DropdownMenuRadioGroup
              value={theme}
              onValueChange={(v) => setTheme(v as ThemePreference)}
            >
              {(
                [
                  { value: "light", label: "浅色", icon: Sun },
                  { value: "dark", label: "深色", icon: Moon },
                  { value: "system", label: "跟随系统", icon: Monitor },
                ] as const
              ).map((opt) => {
                const Icon = opt.icon;
                return (
                  <DropdownMenuRadioItem key={opt.value} value={opt.value}>
                    <Icon className="mr-2 size-3.5" aria-hidden="true" />
                    <span className="flex-1">{opt.label}</span>
                    {theme === opt.value && <Check className="size-3.5 text-primary" aria-hidden="true" />}
                  </DropdownMenuRadioItem>
                );
              })}
            </DropdownMenuRadioGroup>
            <DropdownMenuSeparator />
            <DropdownMenuItem
              onSelect={onLogout}
              className="text-destructive focus:text-destructive"
            >
              <LogOut className="mr-2 size-3.5" aria-hidden="true" />
              退出登录
            </DropdownMenuItem>
          </DropdownMenuContent>
        </DropdownMenu>
      </div>

      <Dialog open={Boolean(renaming)} onOpenChange={(o) => !o && setRenaming(null)}>
        <DialogContent className="sm:max-w-[400px]">
          <DialogHeader>
            <DialogTitle>重命名对话</DialogTitle>
          </DialogHeader>
          <form onSubmit={submitRename} className="space-y-4">
            <div className="space-y-1.5">
              <Label htmlFor="rename-title">对话标题</Label>
              <Input
                id="rename-title"
                name="title"
                autoComplete="off"
                autoFocus
                required
                maxLength={200}
                value={renameValue}
                onChange={(e) => setRenameValue(e.target.value)}
                placeholder="输入新的对话标题…"
              />
            </div>
            <DialogFooter>
              <Button type="button" variant="outline" onClick={() => setRenaming(null)}>
                取消
              </Button>
              <Button type="submit" disabled={renameSaving || !renameValue.trim()}>
                {renameSaving ? "保存中…" : "保存标题"}
              </Button>
            </DialogFooter>
          </form>
        </DialogContent>
      </Dialog>

      <AlertDialog open={Boolean(deleting)} onOpenChange={(o) => !o && setDeleting(null)}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>确认删除该对话？</AlertDialogTitle>
            <AlertDialogDescription>
              将永久移除「{deleting?.title || "新对话"}」的对话记录。正在生成中的对话无法直接删除。
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel autoFocus disabled={deleteBusy}>
              取消
            </AlertDialogCancel>
            <AlertDialogAction
              onClick={confirmDelete}
              disabled={deleteBusy}
              className="bg-destructive text-destructive-foreground hover:bg-destructive/90"
            >
              {deleteBusy ? "删除中…" : "确认删除"}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </aside>
  );
});
