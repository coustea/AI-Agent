// ImagePreview.tsx 提供零边框、零双顶栏的图片 1:1 / 适配切换预览画布（支持缩放与旋转）。
import { useState } from "react";
import { RotateCw, ZoomIn, ZoomOut } from "lucide-react";

import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";

interface ImagePreviewProps {
  src: string;
  alt: string;
  surface?: "default" | "light";
}

export default function ImagePreview({ src, alt, surface = "default" }: ImagePreviewProps) {
  const [actualSize, setActualSize] = useState(false);
  const [scale, setScale] = useState(1);
  const [rotation, setRotation] = useState(0);

  const zoomOut = () => {
    setActualSize(true);
    setScale((s) => Math.max(0.25, Math.round((s - 0.25) * 100) / 100));
  };
  const zoomIn = () => {
    setActualSize(true);
    setScale((s) => Math.min(4, Math.round((s + 0.25) * 100) / 100));
  };
  const toggleActual = () => {
    if (actualSize && scale === 1 && rotation % 360 === 0) {
      setActualSize(false);
    } else {
      setActualSize(true);
      setScale(1);
    }
  };

  return (
    <div
      className={cn(
        "relative h-full w-full overflow-hidden",
        surface === "light" ? "diagram-light-surface" : "bg-background",
      )}
    >
      <div className="flex h-full w-full items-center justify-center overflow-auto overscroll-contain thin-scrollbar">
        <img
          src={src}
          alt={alt}
          onClick={toggleActual}
          style={
            actualSize || rotation !== 0
              ? { transform: `scale(${scale}) rotate(${rotation}deg)`, transformOrigin: "center" }
              : undefined
          }
          className={cn(
            "select-none transition-transform duration-150 ease-out",
            actualSize ? "max-w-none cursor-zoom-out" : "max-h-full max-w-full cursor-zoom-in object-contain",
          )}
        />
      </div>

      <div className="absolute right-4 bottom-4 z-10 flex items-center gap-0.5 rounded-full bg-card/85 p-1 shadow-floating backdrop-blur-md dark:bg-card/90">
        <Button
          type="button"
          variant="ghost"
          size="icon-xs"
          onClick={zoomOut}
          aria-label="缩小"
          title="缩小"
          className="rounded-full text-muted-foreground hover:text-foreground"
        >
          <ZoomOut className="size-3.5" aria-hidden="true" />
        </Button>
        <Button
          type="button"
          variant="ghost"
          size="xs"
          onClick={toggleActual}
          aria-label="切换 1:1 原始尺寸与适配窗口"
          title="切换 1:1 / 适配"
          className="h-6 rounded-full px-2 font-mono text-[11px] tabular-nums text-foreground"
        >
          {actualSize ? `${Math.round(scale * 100)}%` : "1:1"}
        </Button>
        <Button
          type="button"
          variant="ghost"
          size="icon-xs"
          onClick={zoomIn}
          aria-label="放大"
          title="放大"
          className="rounded-full text-muted-foreground hover:text-foreground"
        >
          <ZoomIn className="size-3.5" aria-hidden="true" />
        </Button>
        <Button
          type="button"
          variant="ghost"
          size="icon-xs"
          onClick={() => setRotation((r) => (r + 90) % 360)}
          aria-label="顺时针旋转 90 度"
          title="旋转"
          className="rounded-full text-muted-foreground hover:text-foreground"
        >
          <RotateCw className="size-3.5" aria-hidden="true" />
        </Button>
      </div>
    </div>
  );
}
