import { useEffect, useState, type FormEvent } from "react";
import { Brain, Loader2, Plus, Save, Sparkles, X } from "lucide-react";
import { toast } from "sonner";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Sheet, SheetClose, SheetContent, SheetTitle } from "@/components/ui/sheet";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { api } from "@/lib/api";
import { formatShortTime } from "@/lib/format";
import { cn } from "@/lib/utils";
import type { LearnerProfileUpdatePayload, LearningStyle, ProficiencyLevel } from "@/types/api";

interface LearnerProfileSheetProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
}

const LEVEL_OPTIONS: { value: ProficiencyLevel; label: string; desc: string }[] = [
  { value: "beginner", label: "入门", desc: "循序渐进 + 直观类比" },
  { value: "intermediate", label: "进阶", desc: "工程实践 + 原理串联" },
  { value: "advanced", label: "熟练", desc: "底层机制 + 边界权衡" },
];

const STYLE_OPTIONS: { value: LearningStyle; label: string; desc: string }[] = [
  { value: "code_first", label: "代码优先", desc: "先给最小可运行示例" },
  { value: "theory_first", label: "原理优先", desc: "先讲定义与核心推导" },
  { value: "example_driven", label: "案例驱动", desc: "由具体实例归纳规律" },
  { value: "socratic", label: "苏格拉底式", desc: "通过追问引导思考" },
];

const EMPTY_FORM: LearnerProfileUpdatePayload = {
  background: "",
  learning_goal: "",
  proficiency_level: "intermediate",
  learning_style: "example_driven",
  preferred_languages: [],
  weak_points: [],
  memory_notes: "",
};

function TagInput({
  id,
  label,
  placeholder,
  items,
  onChange,
}: {
  id: string;
  label: string;
  placeholder: string;
  items: string[];
  onChange: (next: string[]) => void;
}) {
  const [input, setInput] = useState("");

  const add = () => {
    const clean = input.trim();
    if (!clean) return;
    if (!items.includes(clean)) {
      onChange([...items, clean]);
    }
    setInput("");
  };

  return (
    <div className="space-y-1.5">
      <Label htmlFor={id} className="text-xs font-medium">
        {label}
      </Label>
      <div className="flex gap-1.5">
        <Input
          id={id}
          name={id}
          autoComplete="off"
          value={input}
          onChange={(e) => setInput(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter") {
              e.preventDefault();
              add();
            }
          }}
          placeholder={placeholder}
          className="h-8 border-input text-xs"
        />
        <Button
          type="button"
          variant="outline"
          size="sm"
          aria-label={`添加${label}`}
          onClick={add}
          className="h-8 shrink-0 px-2.5 text-xs"
        >
          <Plus className="size-3.5" aria-hidden="true" />
        </Button>
      </div>
      {items.length > 0 && (
        <div className="flex flex-wrap gap-1.5 pt-1">
          {items.map((tag) => (
            <span
              key={tag}
              className="inline-flex items-center gap-1 rounded-md border border-border bg-muted/60 px-2 py-0.5 text-[11px] text-foreground"
            >
              <span>{tag}</span>
              <button
                type="button"
                aria-label={`移除 ${tag}`}
                onClick={() => onChange(items.filter((t) => t !== tag))}
                className="text-muted-foreground hover:text-foreground"
              >
                <X className="size-3" aria-hidden="true" />
              </button>
            </span>
          ))}
        </div>
      )}
    </div>
  );
}

export function LearnerProfileSheet({ open, onOpenChange }: LearnerProfileSheetProps) {
  const [form, setForm] = useState<LearnerProfileUpdatePayload>(EMPTY_FORM);
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [updatedAt, setUpdatedAt] = useState<string>("");

  useEffect(() => {
    if (!open) return;
    const ctrl = new AbortController();
    setLoading(true);
    api
      .getLearnerProfile(ctrl.signal)
      .then((data) => {
        setForm({
          background: data.background || "",
          learning_goal: data.learning_goal || "",
          proficiency_level: data.proficiency_level || "intermediate",
          learning_style: data.learning_style || "example_driven",
          preferred_languages: data.preferred_languages || [],
          weak_points: data.weak_points || [],
          memory_notes: data.memory_notes || "",
        });
        setUpdatedAt(data.updated_at || "");
      })
      .catch((err) => {
        if ((err as Error).name === "AbortError") return;
        toast.error(err instanceof Error ? err.message : "加载学习画像失败");
      })
      .finally(() => {
        if (!ctrl.signal.aborted) setLoading(false);
      });
    return () => ctrl.abort();
  }, [open]);

  const handleSave = async (e: FormEvent) => {
    e.preventDefault();
    setSaving(true);
    try {
      const saved = await api.updateLearnerProfile(form);
      setUpdatedAt(saved.updated_at || "");
      toast.success("已同步学习画像与 Agent 记忆");
      onOpenChange(false);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "保存学习画像失败");
    } finally {
      setSaving(false);
    }
  };

  return (
    <Sheet open={open} onOpenChange={onOpenChange}>
      <SheetContent side="right" className="flex w-full flex-col gap-0 p-0 sm:max-w-[460px]">
        <div className="flex h-12 shrink-0 items-center justify-between gap-2 border-b border-border/70 px-4">
          <div className="flex min-w-0 items-center gap-2">
            <Brain className="size-4 shrink-0 text-accent" aria-hidden="true" />
            <SheetTitle className="truncate font-serif text-[15px] font-semibold">学习画像与长期记忆</SheetTitle>
          </div>
          <div className="flex shrink-0 items-center gap-2">
            {formatShortTime(updatedAt) && (
              <span className="font-mono text-[11px] tabular-nums text-muted-foreground">
                {formatShortTime(updatedAt)} 同步
              </span>
            )}
            <SheetClose
              aria-label="关闭学习画像"
              className="flex size-7 items-center justify-center rounded-lg text-muted-foreground transition-colors hover:bg-muted hover:text-foreground"
            >
              <X className="size-4" aria-hidden="true" />
            </SheetClose>
          </div>
        </div>

        {loading ? (
          <div className="flex flex-1 items-center justify-center gap-2 text-xs text-muted-foreground">
            <Loader2 className="size-4 animate-spin" aria-hidden="true" />
            <span>正在读取学习画像与 /memory/AGENTS.md…</span>
          </div>
        ) : (
          <form onSubmit={handleSave} className="flex min-h-0 flex-1 flex-col">
            <Tabs defaultValue="profile" className="flex min-h-0 flex-1 flex-col">
              <div className="shrink-0 border-b border-border/70 px-4 py-2.5">
                <TabsList className="grid h-8 w-full grid-cols-2">
                  <TabsTrigger value="profile" className="text-xs">
                    基础画像
                  </TabsTrigger>
                  <TabsTrigger value="memory" className="text-xs">
                    Agent 记忆 (AGENTS.md)
                  </TabsTrigger>
                </TabsList>
              </div>

              <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain thin-scrollbar">
                <TabsContent value="profile" className="m-0 space-y-4 p-4">
                  <div className="space-y-1.5">
                    <Label htmlFor="lp-bg" className="text-xs font-medium">
                      学习背景
                    </Label>
                    <Input
                      id="lp-bg"
                      name="background"
                      autoComplete="off"
                      maxLength={200}
                      value={form.background}
                      onChange={(e) => setForm((f) => ({ ...f, background: e.target.value }))}
                      placeholder="例如：计算机专业大三 / 后端开发转 AI 工程…"
                      className="h-9 border-input text-xs"
                    />
                  </div>

                  <div className="space-y-1.5">
                    <Label htmlFor="lp-goal" className="text-xs font-medium">
                      核心学习目标
                    </Label>
                    <textarea
                      id="lp-goal"
                      name="learning_goal"
                      autoComplete="off"
                      rows={3}
                      maxLength={1000}
                      value={form.learning_goal}
                      onChange={(e) => setForm((f) => ({ ...f, learning_goal: e.target.value }))}
                      placeholder="例如：两个月内攻克操作系统与计算机网络 408 核心考点，并能手写代码复现…"
                      className="w-full resize-none rounded-md border border-input bg-background px-3 py-2 text-xs leading-relaxed text-foreground placeholder:text-muted-foreground focus-visible:border-ring focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/25"
                    />
                  </div>

                  <fieldset className="space-y-1.5">
                    <legend className="text-xs font-medium text-foreground">当前基础水平</legend>
                    <div className="grid grid-cols-3 gap-2">
                      {LEVEL_OPTIONS.map((opt) => (
                        <button
                          key={opt.value}
                          type="button"
                          aria-pressed={form.proficiency_level === opt.value}
                          onClick={() => setForm((f) => ({ ...f, proficiency_level: opt.value }))}
                          className={cn(
                            "rounded-lg border p-2 text-left transition-colors",
                            form.proficiency_level === opt.value
                              ? "border-accent bg-accent-soft font-medium"
                              : "border-border hover:bg-muted/50",
                          )}
                        >
                          <div className="text-xs text-foreground">{opt.label}</div>
                          <div className="mt-0.5 text-[10.5px] leading-snug text-muted-foreground">{opt.desc}</div>
                        </button>
                      ))}
                    </div>
                  </fieldset>

                  <fieldset className="space-y-1.5">
                    <legend className="text-xs font-medium text-foreground">偏好教学风格</legend>
                    <div className="grid grid-cols-2 gap-2">
                      {STYLE_OPTIONS.map((opt) => (
                        <button
                          key={opt.value}
                          type="button"
                          aria-pressed={form.learning_style === opt.value}
                          onClick={() => setForm((f) => ({ ...f, learning_style: opt.value }))}
                          className={cn(
                            "rounded-lg border p-2.5 text-left transition-colors",
                            form.learning_style === opt.value
                              ? "border-accent bg-accent-soft font-medium"
                              : "border-border hover:bg-muted/50",
                          )}
                        >
                          <div className="text-xs text-foreground">{opt.label}</div>
                          <div className="mt-0.5 text-[10.5px] text-muted-foreground">{opt.desc}</div>
                        </button>
                      ))}
                    </div>
                  </fieldset>

                  <TagInput
                    id="lp-langs"
                    label="熟悉 / 偏好编程语言"
                    placeholder="输入语言后回车，如 Python、Go、C++…"
                    items={form.preferred_languages}
                    onChange={(next) => setForm((f) => ({ ...f, preferred_languages: next }))}
                  />

                  <TagInput
                    id="lp-weak"
                    label="薄弱知识点"
                    placeholder="输入知识点后回车，如 TCP 拥塞控制、B+树…"
                    items={form.weak_points}
                    onChange={(next) => setForm((f) => ({ ...f, weak_points: next }))}
                  />
                </TabsContent>

                <TabsContent value="memory" className="m-0 space-y-3 p-4">
                  <div className="flex items-start gap-2 rounded-lg border border-border/80 bg-accent-soft/50 p-3 text-[11.5px] leading-relaxed text-muted-foreground">
                    <Sparkles className="mt-0.5 size-3.5 shrink-0 text-accent" aria-hidden="true" />
                    <span>
                      此处内容与 Agent 的 <code className="font-mono text-foreground">/memory/AGENTS.md</code> 实时双向同步。
                      对话中 TutorAgent 发现你的新偏好或纠错时会自动追加到下方，你也可以随时手动编辑。
                    </span>
                  </div>

                  <div className="space-y-1.5">
                    <Label htmlFor="lp-notes" className="text-xs font-medium">
                      长期记忆笔记（Markdown）
                    </Label>
                    <textarea
                      id="lp-notes"
                      name="memory_notes"
                      autoComplete="off"
                      spellCheck={false}
                      rows={15}
                      maxLength={8000}
                      value={form.memory_notes}
                      onChange={(e) => setForm((f) => ({ ...f, memory_notes: e.target.value }))}
                      placeholder="- 偏好用 Python 3.13 代码举例&#10;- 讲解算法时先画状态转移表再写代码…"
                      className="w-full resize-y rounded-lg border border-input bg-background p-3 font-mono text-xs leading-relaxed text-foreground placeholder:text-muted-foreground focus-visible:border-ring focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/25"
                    />
                  </div>
                </TabsContent>
              </div>
            </Tabs>

            <div className="flex shrink-0 items-center justify-end gap-2 border-t border-border px-4 py-3">
              <Button type="button" variant="outline" size="sm" onClick={() => onOpenChange(false)}>
                取消
              </Button>
              <Button type="submit" size="sm" disabled={saving} className="gap-1.5">
                {saving ? (
                  <Loader2 className="size-3.5 animate-spin" aria-hidden="true" />
                ) : (
                  <Save className="size-3.5" aria-hidden="true" />
                )}
                <span>{saving ? "保存中…" : "保存并同步"}</span>
              </Button>
            </div>
          </form>
        )}
      </SheetContent>
    </Sheet>
  );
}
