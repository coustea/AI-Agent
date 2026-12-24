// TaskPlanCard.tsx 在助手消息内渲染极简清单式实时执行计划，与对话流自然融合。
import { memo } from "react";
import { CheckCircle2, Circle } from "lucide-react";

import type { TodoEntry } from "@/lib/messageTimeline";
import { cn } from "@/lib/utils";

interface TaskPlanCardProps {
  todos: TodoEntry[];
  streaming: boolean;
}

/** 2×2 轻脉冲点阵图标，用于标识当前正在推进的步骤。 */
function ActiveStepDots({ animate }: { animate: boolean }) {
  return (
    <span
      aria-hidden="true"
      className="mt-[3px] grid size-3.5 shrink-0 grid-cols-2 place-items-center gap-[2px] p-[1px]"
    >
      <span
        className={cn(
          "size-[4px] rounded-full bg-foreground/85",
          animate && "animate-pulse",
        )}
      />
      <span
        className={cn(
          "size-[4px] rounded-full bg-foreground/45",
          animate && "animate-pulse [animation-delay:150ms]",
        )}
      />
      <span
        className={cn(
          "size-[4px] rounded-full bg-foreground/45",
          animate && "animate-pulse [animation-delay:300ms]",
        )}
      />
      <span
        className={cn(
          "size-[4px] rounded-full bg-foreground/85",
          animate && "animate-pulse [animation-delay:450ms]",
        )}
      />
    </span>
  );
}

/** 单轮助手消息内的极简任务清单：实时原地更新最新 write_todos 状态。 */
export const TaskPlanCard = memo(function TaskPlanCard({
  todos,
  streaming,
}: TaskPlanCardProps) {
  if (todos.length === 0) return null;

  return (
    <div
      role="region"
      aria-label="执行计划"
      className="my-1.5 rounded-xl border border-foreground/[0.09] bg-card/55 px-3.5 py-2.5 dark:border-white/[0.1] dark:bg-white/[0.02]"
    >
      <ul className="space-y-2 text-[13px] leading-snug">
        {todos.map((item, idx) => {
          const done = item.status === "completed";
          const inProgress = item.status === "in_progress";
          return (
            <li key={`${item.content}-${idx}`} className="flex items-start gap-2.5">
              {done ? (
                <CheckCircle2
                  className="mt-[2px] size-3.5 shrink-0 text-muted-foreground/75"
                  strokeWidth={1.85}
                  aria-hidden="true"
                />
              ) : inProgress ? (
                <ActiveStepDots animate={streaming} />
              ) : (
                <Circle
                  className="mt-[2px] size-3.5 shrink-0 text-muted-foreground/55"
                  strokeWidth={1.85}
                  aria-hidden="true"
                />
              )}
              <span
                className={cn(
                  "min-w-0 flex-1 break-words",
                  done
                    ? "text-muted-foreground"
                    : inProgress
                      ? "font-medium text-foreground"
                      : "text-foreground/85",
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
});
