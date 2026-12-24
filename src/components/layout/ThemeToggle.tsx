// ThemeToggle.tsx 提供共享的明暗主题切换按钮，统一认证页与对话顶栏的图标、提示和可访问标签。
import { Moon, Sun } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { useTheme } from "@/hooks/useTheme";

/** 切换浅色/深色主题的图标按钮；语言和图标随当前主题变化。 */
export function ThemeToggle() {
  const { isDark, setTheme } = useTheme();
  const label = isDark ? "切换到浅色模式" : "切换到深色模式";

  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <Button
          type="button"
          variant="ghost"
          size="icon-sm"
          aria-label={label}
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
      <TooltipContent>{label}</TooltipContent>
    </Tooltip>
  );
}
