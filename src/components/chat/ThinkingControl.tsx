// ThinkingControl.tsx 提供深度思考开关与按需展开的强度选择；两项值随每轮运行请求显式上传。
import { Brain, Check, ChevronDown } from "lucide-react";

import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuLabel,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Toggle } from "@/components/ui/toggle";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { REASONING_EFFORTS, isReasoningEffort, reasoningEffortLabel } from "@/lib/thinking";
import type { ReasoningEffort } from "@/types/api";

interface ThinkingControlProps {
  enableThinking: boolean;
  reasoningEffort: ReasoningEffort;
  onEnableThinkingChange: (enabled: boolean) => void;
  onReasoningEffortChange: (effort: ReasoningEffort) => void;
}

/** 深度思考开关与条件强度菜单：关闭思考时隐藏强度胶囊，减少输入栏冗余与低对比度禁用态。 */
export function ThinkingControl({
  enableThinking,
  reasoningEffort,
  onEnableThinkingChange,
  onReasoningEffortChange,
}: ThinkingControlProps) {
  const effortText = reasoningEffortLabel(reasoningEffort);

  return (
    <div className="flex shrink-0 items-center gap-1">
      <Tooltip>
        <TooltipTrigger asChild>
          <Toggle
            variant="pill"
            pressed={enableThinking}
            onPressedChange={onEnableThinkingChange}
            aria-label={enableThinking ? "关闭深度思考" : "开启深度思考"}
            className="h-8 shrink-0 gap-1.5 whitespace-nowrap px-2.5 text-xs"
          >
            <Brain className="size-3.5 shrink-0" aria-hidden="true" />
            <span className="hidden @[440px]:inline">深度思考</span>
          </Toggle>
        </TooltipTrigger>
        <TooltipContent>
          {enableThinking ? `已开启深度思考（强度：${effortText}，点击关闭）` : "点击开启深度思考"}
        </TooltipContent>
      </Tooltip>

      {enableThinking && (
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <Button
              type="button"
              variant="ghost"
              size="sm"
              aria-label={`思考强度：${effortText}`}
              title="选择思考强度"
              className="h-7 shrink-0 gap-0.5 whitespace-nowrap rounded-full bg-accent-soft/80 px-2.5 text-[11.5px] font-medium text-accent hover:bg-accent-soft hover:text-accent"
            >
              <span>{effortText}</span>
              <ChevronDown className="size-3 shrink-0 opacity-75" aria-hidden="true" />
            </Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent side="top" align="start" className="w-36">
            <DropdownMenuLabel>思考强度</DropdownMenuLabel>
            <DropdownMenuRadioGroup
              value={reasoningEffort}
              onValueChange={(value) => {
                if (isReasoningEffort(value)) onReasoningEffortChange(value);
              }}
            >
              {REASONING_EFFORTS.map((effort) => (
                <DropdownMenuRadioItem key={effort} value={effort} className="gap-2">
                  <span className="flex-1">{reasoningEffortLabel(effort)}</span>
                  {reasoningEffort === effort && (
                    <Check className="size-3.5 shrink-0 text-primary" aria-hidden="true" />
                  )}
                </DropdownMenuRadioItem>
              ))}
            </DropdownMenuRadioGroup>
          </DropdownMenuContent>
        </DropdownMenu>
      )}
    </div>
  );
}
