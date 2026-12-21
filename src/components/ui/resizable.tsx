import { GripVertical } from "lucide-react";
import {
  Group,
  Panel,
  Separator,
  type GroupProps,
  type PanelProps,
  type SeparatorProps,
} from "react-resizable-panels";

import { cn } from "@/lib/utils";

export function ResizablePanelGroup({ className, ...props }: GroupProps) {
  return (
    <Group
      data-slot="resizable-panel-group"
      className={cn("flex size-full", className)}
      {...props}
    />
  );
}

export function ResizablePanel(props: PanelProps) {
  return <Panel data-slot="resizable-panel" {...props} />;
}

export function ResizableHandle({
  withHandle,
  className,
  ...props
}: SeparatorProps & {
  withHandle?: boolean;
}) {
  return (
    <Separator
      data-slot="resizable-handle"
      className={cn(
        "group/handle relative flex w-px shrink-0 items-center justify-center bg-foreground/[0.06] transition-colors after:absolute after:inset-y-0 after:left-1/2 after:w-2.5 after:-translate-x-1/2 hover:bg-primary/45 focus-visible:ring-1 focus-visible:ring-ring focus-visible:outline-none data-[separator='active']:bg-primary/70 dark:bg-white/[0.08]",
        className,
      )}
      {...props}
    >
      {withHandle && (
        <div className="z-10 flex h-7 w-3 items-center justify-center rounded-full bg-card text-muted-foreground opacity-0 shadow-control ring-1 ring-foreground/[0.06] transition-opacity duration-150 group-hover/handle:opacity-100 group-data-[separator='active']/handle:opacity-100 dark:ring-white/[0.08]">
          <GripVertical className="size-2.5" aria-hidden="true" />
        </div>
      )}
    </Separator>
  );
}
