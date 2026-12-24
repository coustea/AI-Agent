import { memo, type ReactNode } from "react";
import {
  BookOpen,
  Brain,
  Code2,
  FileText,
  Library,
  Presentation,
} from "lucide-react";

import { BrandMark } from "@/components/BrandMark";
import { Button } from "@/components/ui/button";

interface EmptyStateProps {
  username: string;
  onPickPrompt: (text: string) => void;
  onOpenKnowledge: () => void;
  onOpenProfile: () => void;
  composer: ReactNode;
}

const STARTERS = [
  {
    icon: Code2,
    label: "交互 HTML 图解",
    prompt:
      "用一份可交互的 HTML 图解演示 TCP 三次握手与四次挥手的状态变化过程，支持逐步播放和查看报文标志位。",
  },
  {
    icon: BookOpen,
    label: "拆解 Go context",
    prompt:
      "用最小可运行的 Go 示例讲清楚 context.WithCancel 和 context.WithTimeout 的底层传播机制，并对比常见误用。",
  },
  {
    icon: FileText,
    label: "整理知识库笔记",
    prompt:
      "请结合我上传的参考文档与知识库资料，提炼核心框架、列出关键公式或结论，并整理一份结构化 Markdown 复习笔记保存到工作区。",
  },
  {
    icon: Presentation,
    label: "制作教学课件",
    prompt:
      "围绕「HTTP/2 多路复用与队头阻塞」制作一份 6 页结构清晰的教学 PPTX 课件并保存到工作区。",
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
    <div className="mx-auto flex min-h-full w-full max-w-[740px] flex-col justify-center px-4 py-12 sm:px-6 sm:py-16">
      {/* Claude 标志性居中衬线问候 */}
      <div className="mb-8 flex flex-col items-center text-center">
        <div className="mb-4 flex items-center justify-center gap-3">
          <BrandMark className="size-7 text-primary sm:size-8" />
          <h2 className="font-serif text-[30px] font-normal tracking-[-0.025em] text-foreground sm:text-[36px]">
            {greeting}，{username}
          </h2>
        </div>
        <p className="max-w-[46ch] text-balance text-[13.5px] leading-relaxed text-muted-foreground">
          今天想深入研习什么主题？支持多智能体协作、个人知识库检索与交互图解交付。
        </p>
      </div>

      {composer}

      {/* Claude 风格轻量快捷提示胶囊 */}
      <div className="mt-5 flex flex-wrap items-center justify-center gap-2">
        {STARTERS.map((item) => {
          const Icon = item.icon;
          return (
            <Button
              key={item.label}
              type="button"
              variant="ghost"
              size="sm"
              onClick={() => onPickPrompt(item.prompt)}
              className="h-8.5 rounded-full bg-card/85 px-3.5 text-[12.5px] font-normal text-foreground/85 shadow-control ring-1 ring-foreground/[0.05] hover:bg-card hover:text-foreground hover:ring-primary/25 dark:ring-white/[0.07]"
            >
              <Icon className="size-3.5 text-primary" aria-hidden="true" />
              <span>{item.label}</span>
            </Button>
          );
        })}
      </div>

      <div className="mt-6 flex flex-wrap items-center justify-center gap-2 text-xs text-muted-foreground lg:hidden">
        <Button
          type="button"
          variant="ghost"
          size="xs"
          onClick={onOpenKnowledge}
          className="text-muted-foreground hover:text-foreground"
        >
          <Library className="size-3.5 text-primary" aria-hidden="true" />
          <span>个人知识库</span>
        </Button>
        <span aria-hidden="true" className="text-border">
          ·
        </span>
        <Button
          type="button"
          variant="ghost"
          size="xs"
          onClick={onOpenProfile}
          className="text-muted-foreground hover:text-foreground"
        >
          <Brain className="size-3.5 text-primary" aria-hidden="true" />
          <span>学习画像</span>
        </Button>
      </div>
    </div>
  );
});
