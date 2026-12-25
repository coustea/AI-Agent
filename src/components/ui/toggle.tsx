import * as React from "react";
import * as TogglePrimitive from "@radix-ui/react-toggle";
import { cva, type VariantProps } from "class-variance-authority";

import { cn } from "@/lib/utils";

const toggleVariants = cva(
  "inline-flex cursor-pointer items-center justify-center gap-1.5 rounded-lg text-xs font-medium transition-colors outline-none hover:bg-muted hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring/40 disabled:pointer-events-none disabled:opacity-45 data-[state=on]:bg-accent-soft data-[state=on]:text-accent [&_svg]:pointer-events-none [&_svg]:shrink-0",
  {
    variants: {
      variant: {
        default: "bg-transparent text-muted-foreground",
        outline:
          "border border-border bg-card text-muted-foreground data-[state=on]:border-accent/35 data-[state=on]:bg-accent-soft data-[state=on]:text-accent",
        pill: "rounded-full border-0 text-muted-foreground data-[state=on]:bg-accent-soft data-[state=on]:text-accent",
      },
      size: {
        default: "h-8 px-2.5",
        sm: "h-7 px-2",
        xs: "h-6 px-2 text-[11px]",
        icon: "size-7",
      },
    },
    defaultVariants: {
      variant: "default",
      size: "default",
    },
  },
);

export function Toggle({
  className,
  variant,
  size,
  pressed,
  ...props
}: React.ComponentProps<typeof TogglePrimitive.Root> & VariantProps<typeof toggleVariants>) {
  // TooltipTrigger asChild 会注入自身的 data-state；受控开关必须以 pressed 为准，否则 data-[state=on] 样式不生效。
  const stateProps: { "data-state"?: "on" | "off" } =
    pressed === undefined ? {} : { "data-state": pressed ? "on" : "off" };
  return (
    <TogglePrimitive.Root
      data-slot="toggle"
      className={cn(toggleVariants({ variant, size, className }))}
      {...props}
      pressed={pressed}
      {...stateProps}
    />
  );
}
