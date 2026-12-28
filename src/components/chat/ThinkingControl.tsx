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
import { REASONING_EFFORTS, reasoningEffortLabel } from "@/lib/thinking";
import { cn } from "@/lib/utils";
import type { ReasoningEffort } from "@/types/api";

interface ThinkingControlProps {
  enableThinking: boolean;
  reasoningEffort: ReasoningEffort;
  availableEfforts?: readonly ReasoningEffort[];
  onEnableThinkingChange: (enabled: boolean) => void;
  onReasoningEffortChange: (effort: ReasoningEffort) => void;
}

/** 深度思考开关与条件强度菜单：开启时合并为单一激活胶囊，关闭时收起强度下拉。 */
export function ThinkingControl({
  enableThinking,
  reasoningEffort,
  availableEfforts,
  onEnableThinkingChange,
  onReasoningEffortChange,
}: ThinkingControlProps) {
  const efforts = availableEfforts === undefined ? REASONING_EFFORTS : availableEfforts;
  if (efforts.length === 0) return null;
  const effectiveEffort = efforts.includes(reasoningEffort) ? reasoningEffort : efforts[0];
  const effortText = reasoningEffortLabel(effectiveEffort);

  return (
    <div
      className={cn(
        "flex shrink-0 items-center rounded-full transition-colors",
        enableThinking && "bg-accent-soft/85 text-accent dark:bg-accent-soft",
      )}
    >
      <Tooltip>
        <TooltipTrigger asChild>
          <Toggle
            variant="pill"
            pressed={enableThinking}
            onPressedChange={onEnableThinkingChange}
            aria-label={enableThinking ? "关闭深度思考" : "开启深度思考"}
            className={cn(
              "h-8 shrink-0 gap-1.5 whitespace-nowrap px-2.5 text-xs",
              enableThinking && "bg-transparent text-accent hover:bg-accent-soft/90 data-[state=on]:bg-transparent data-[state=on]:text-accent",
            )}
          >
            <Brain className="size-3.5 shrink-0" aria-hidden="true" />
            <span className="hidden @[440px]:inline">深度思考</span>
          </Toggle>
        </TooltipTrigger>
        <TooltipContent>
          {enableThinking ? `已开启深度思考（强度：${effortText}，点击关闭）` : "点击开启深度思考"}
        </TooltipContent>
      </Tooltip>

      {enableThinking && efforts.length > 1 && (
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <Button
              type="button"
              variant="ghost"
              size="sm"
              aria-label={`思考强度：${effortText}`}
              title="选择思考强度"
              className="h-8 shrink-0 gap-0.5 whitespace-nowrap rounded-full pr-2.5 pl-1 text-[11.5px] font-medium text-accent hover:bg-accent-soft hover:text-accent"
            >
              <span>{effortText}</span>
              <ChevronDown className="size-3 shrink-0 opacity-75" aria-hidden="true" />
            </Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent side="top" align="start" className="w-36">
            <DropdownMenuLabel>思考强度</DropdownMenuLabel>
            <DropdownMenuRadioGroup
              value={effectiveEffort}
              onValueChange={(value) => onReasoningEffortChange(value as ReasoningEffort)}
            >
              {efforts.map((effort) => (
                <DropdownMenuRadioItem key={effort} value={effort} className="gap-2">
                  <span className="flex-1">{reasoningEffortLabel(effort)}</span>
                  {effectiveEffort === effort && (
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
