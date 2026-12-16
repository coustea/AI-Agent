import { memo, type ReactNode } from "react";
import {
  ArrowUpRight,
  BookOpen,
  Brain,
  FileSpreadsheet,
  Library,
  Presentation,
  Video,
} from "lucide-react";

import { BrandMark } from "@/components/BrandMark";

interface EmptyStateProps {
  username?: string;
  onPickPrompt: (text: string) => void;
  onOpenKnowledge?: () => void;
  onOpenProfile?: () => void;
  composer: ReactNode;
}

const STARTERS = [
  {
    icon: BookOpen,
    title: "拆解概念与最小代码",
    description: "Go context 取消传播机制与常见误用",
    prompt:
      "用最小可运行的 Go 示例讲清楚 context.WithCancel 和 context.WithTimeout 的底层传播机制，并对比常见误用。",
  },
  {
    icon: FileSpreadsheet,
    title: "阅读文档并生成笔记",
    description: "提炼上传材料核心框架到工作区 Markdown",
    prompt:
      "请结合我上传的参考文档，提炼核心框架、列出关键公式或结论，并整理一份结构化 Markdown 复习笔记保存到工作区。",
  },
  {
    icon: Presentation,
    title: "制作可交付 PPT 课件",
    description: "生成 6 页 HTTP/2 多路复用教学幻灯片",
    prompt:
      "围绕「HTTP/2 多路复用与队头阻塞」制作一份 6 页结构清晰的教学 PPTX 课件并保存到工作区。",
  },
  {
    icon: Video,
    title: "生成算法讲解动画",
    description: "使用 HyperFrames 输出二分查找 MP4 视频",
    prompt:
      "使用 HyperFrames 制作一段 20 秒的 MP4 动画讲解视频，演示二分查找每一步区间如何收敛。",
  },
];

function getGreeting(): string {
  const h = new Date().getHours();
  if (h < 6) return "夜深了";
  if (h < 12) return "早上好";
  if (h < 18) return "下午好";
  return "晚上好";
}

export const EmptyState = memo(function EmptyState({
  username,
  onPickPrompt,
  onOpenKnowledge,
  onOpenProfile,
  composer,
}: EmptyStateProps) {
  const greeting = getGreeting();

  return (
    <div className="mx-auto flex min-h-full w-full max-w-[768px] flex-col justify-center px-4 py-10 sm:px-6 sm:py-12">
      <div className="mb-7 flex flex-col items-center text-center">
        <div className="mb-3.5 flex size-10 items-center justify-center rounded-2xl bg-accent-soft text-accent ring-1 ring-accent/15">
          <BrandMark className="size-5" />
        </div>
        <h2 className="font-serif text-[28px] font-normal tracking-[-0.025em] text-foreground sm:text-[34px]">
          {username ? `${greeting}，${username}` : `${greeting}，今天想学什么？`}
        </h2>
        <p className="mt-2 max-w-[46ch] text-[14px] leading-relaxed text-muted-foreground">
          对话研习、文档精读与工具执行，直接在工作区交付笔记、图解与课件。
        </p>
      </div>

      {/* 居中悬浮主输入框 */}
      {composer}

      {/* 2x2 结构化研习场景入口：清晰呈现任务标题与具体产出示例 */}
      <div className="mt-6 grid grid-cols-1 gap-2 sm:grid-cols-2">
        {STARTERS.map((item) => {
          const Icon = item.icon;
          return (
            <button
              key={item.title}
              type="button"
              onClick={() => onPickPrompt(item.prompt)}
              className="group interactive-press flex items-start gap-3 rounded-2xl border border-border/80 bg-card/80 px-3.5 py-3 text-left transition-colors hover:border-accent/35 hover:bg-card"
            >
              <div className="mt-0.5 flex size-7 shrink-0 items-center justify-center rounded-lg bg-muted/80 text-muted-foreground transition-colors group-hover:bg-accent-soft group-hover:text-accent">
                <Icon className="size-3.5" aria-hidden="true" />
              </div>
              <div className="min-w-0 flex-1">
                <div className="flex items-center justify-between gap-1 text-[13px] font-medium text-foreground">
                  <span className="truncate">{item.title}</span>
                  <ArrowUpRight
                    className="size-3.5 shrink-0 text-muted-foreground/50 transition-transform group-hover:translate-x-0.5 group-hover:-translate-y-0.5 group-hover:text-accent"
                    aria-hidden="true"
                  />
                </div>
                <p className="mt-0.5 line-clamp-1 text-[12px] text-muted-foreground">
                  {item.description}
                </p>
              </div>
            </button>
          );
        })}
      </div>

      {(onOpenKnowledge || onOpenProfile) && (
        <div className="mt-5 flex flex-wrap items-center justify-center gap-x-5 gap-y-2 text-xs text-muted-foreground">
          {onOpenKnowledge && (
            <button
              type="button"
              onClick={onOpenKnowledge}
              className="inline-flex items-center gap-1.5 transition-colors hover:text-foreground"
            >
              <Library className="size-3.5 text-accent" aria-hidden="true" />
              <span>导入个人知识库资料</span>
            </button>
          )}
          {onOpenProfile && (
            <button
              type="button"
              onClick={onOpenProfile}
              className="inline-flex items-center gap-1.5 transition-colors hover:text-foreground"
            >
              <Brain className="size-3.5 text-accent" aria-hidden="true" />
              <span>配置学习画像与长期记忆</span>
            </button>
          )}
        </div>
      )}
    </div>
  );
});
