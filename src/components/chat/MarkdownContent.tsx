import {
  Children,
  cloneElement,
  isValidElement,
  useMemo,
  useState,
  type ComponentProps,
  type ReactElement,
  type ReactNode,
} from "react";
import {
  AlertCircle,
  AlertTriangle,
  Check,
  Copy,
  Download,
  ExternalLink,
  Info,
  Lightbulb,
  Loader2,
  Maximize2,
  OctagonAlert,
  RotateCcw,
  X,
  ZoomIn,
  ZoomOut,
} from "lucide-react";
import {
  defaultComponents,
  Streamdown,
  type Components,
  type IconMap,
  type MermaidErrorComponentProps,
  type MermaidOptions,
  type StreamdownTranslations,
} from "streamdown";
import { createCodePlugin } from "@streamdown/code";
import { createMathPlugin } from "@streamdown/math";
import { createMermaidPlugin } from "@streamdown/mermaid";
import { cjk } from "@streamdown/cjk";
import Lightbox from "yet-another-react-lightbox";
import DownloadPlugin from "yet-another-react-lightbox/plugins/download";
import Fullscreen from "yet-another-react-lightbox/plugins/fullscreen";
import Zoom from "yet-another-react-lightbox/plugins/zoom";

import { SvgDiagramBlock } from "@/components/chat/SvgDiagramBlock";
import { useDocumentDarkMode } from "@/hooks/useTheme";

const codePlugin = createCodePlugin({
  themes: ["github-light", "github-dark"],
});

const mathPlugin = createMathPlugin({
  singleDollarTextMath: true,
});

const mermaidPlugin = createMermaidPlugin();

const plugins = {
  code: codePlugin,
  math: mathPlugin,
  mermaid: mermaidPlugin,
  cjk,
  renderers: [{ language: ["svg"], component: SvgDiagramBlock }],
};

const CODE_BLOCK_RAW_LANGUAGES = ["text", "txt", "ascii", "plaintext", "tree"];

const STREAMDOWN_TRANSLATIONS: Partial<StreamdownTranslations> = {
  close: "关闭",
  copied: "已复制",
  copyCode: "复制代码",
  copyLink: "复制链接",
  copyTable: "复制表格",
  copyTableAsCsv: "复制为 CSV",
  copyTableAsMarkdown: "复制为 Markdown",
  copyTableAsTsv: "复制为 TSV",
  downloadDiagram: "下载图表",
  downloadDiagramAsMmd: "下载为 .mmd",
  downloadDiagramAsPng: "下载为 PNG",
  downloadDiagramAsSvg: "下载为 SVG",
  downloadFile: "下载文件",
  downloadImage: "下载图片",
  downloadTable: "下载表格",
  downloadTableAsCsv: "下载为 CSV",
  downloadTableAsMarkdown: "下载为 Markdown",
  errorMermaid: "Mermaid 图表渲染失败",
  exitFullscreen: "退出全屏",
  externalLinkWarning: "即将打开外部链接，请确认链接来源可信：",
  imageNotAvailable: "图片暂不可用",
  mermaidAriaLabel: "Mermaid 图表",
  mermaidFormatMmd: "MMD",
  mermaidFormatPng: "PNG",
  mermaidFormatSvg: "SVG",
  openExternalLink: "打开外部链接",
  openLink: "打开链接",
  resetView: "重置视图",
  tableFormatCsv: "CSV",
  tableFormatMarkdown: "Markdown",
  tableFormatTsv: "TSV",
  viewFullscreen: "全屏查看",
  zoomIn: "放大",
  zoomOut: "缩小",
};

const STREAMDOWN_ICONS: Partial<IconMap> = {
  CheckIcon: Check,
  CopyIcon: Copy,
  DownloadIcon: Download,
  ExternalLinkIcon: ExternalLink,
  Loader2Icon: Loader2,
  Maximize2Icon: Maximize2,
  RotateCcwIcon: RotateCcw,
  XIcon: X,
  ZoomInIcon: ZoomIn,
  ZoomOutIcon: ZoomOut,
};

const STREAMDOWN_CONTROLS = {
  code: true,
  table: { copy: true, download: true, fullscreen: true },
  mermaid: { copy: true, download: true, fullscreen: true, panZoom: true },
  image: { download: true },
} as const;

type CalloutKind = "note" | "tip" | "important" | "warning" | "caution";

const CALLOUT_META: Record<CalloutKind, { label: string; icon: typeof Info }> = {
  note: { label: "说明", icon: Info },
  tip: { label: "提示", icon: Lightbulb },
  important: { label: "重要", icon: AlertCircle },
  warning: { label: "注意", icon: AlertTriangle },
  caution: { label: "警告", icon: OctagonAlert },
};

const CALLOUT_RE = /^\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\](?:\r?\n|[ \t]+)?/i;

function extractCallout(children: ReactNode): { kind: CalloutKind; body: ReactNode[] } | null {
  const nodes = Children.toArray(children);
  const firstIdx = nodes.findIndex((n) => typeof n !== "string" || n.trim() !== "");
  if (firstIdx < 0) return null;

  const firstEl = nodes[firstIdx];
  if (!isValidElement<{ children?: ReactNode }>(firstEl)) return null;

  const pChildren = Children.toArray(firstEl.props.children);
  const lead = pChildren[0];
  if (typeof lead !== "string") return null;

  const match = CALLOUT_RE.exec(lead);
  if (!match) return null;

  const kind = match[1]!.toLowerCase() as CalloutKind;
  const remainder = lead.slice(match[0].length);
  const nextPChildren = remainder
    ? [remainder, ...pChildren.slice(1)]
    : pChildren.slice(1).filter((item, idx) => !(idx === 0 && isValidElement(item) && item.type === "br"));

  const body = [...nodes];
  if (nextPChildren.length > 0) {
    body[firstIdx] = cloneElement(firstEl as ReactElement<{ children?: ReactNode }>, undefined, ...nextPChildren);
  } else {
    body.splice(firstIdx, 1);
  }
  return { kind, body };
}

function MermaidErrorFallback({ chart, error, retry }: MermaidErrorComponentProps) {
  return (
    <div className="space-y-2 rounded-lg border border-destructive/40 bg-destructive-subtle p-3 text-xs text-destructive">
      <div className="flex items-center justify-between gap-2">
        <span className="font-medium">Mermaid 图表渲染失败：{error}</span>
        <button
          type="button"
          onClick={retry}
          className="inline-flex h-6 shrink-0 items-center gap-1 rounded border border-destructive/40 bg-background px-2 text-[11px] text-foreground hover:bg-muted"
        >
          <RotateCcw className="size-3" aria-hidden="true" />
          <span>重试</span>
        </button>
      </div>
      <details className="text-foreground/80">
        <summary className="cursor-pointer select-none text-[11px] text-muted-foreground">查看原始定义</summary>
        <pre className="mt-1.5 max-h-48 overflow-auto rounded bg-background/80 p-2 font-mono text-[11px]">
          <code>{chart}</code>
        </pre>
      </details>
    </div>
  );
}

const IMAGE_LIGHTBOX_PLUGINS = [Zoom, Fullscreen, DownloadPlugin];
const IMAGE_LIGHTBOX_RENDER = { buttonPrev: () => null, buttonNext: () => null };

function MarkdownBlockquote({ children, ...props }: ComponentProps<typeof defaultComponents.blockquote>) {
  const callout = extractCallout(children);
  if (!callout) {
    return <defaultComponents.blockquote {...props}>{children}</defaultComponents.blockquote>;
  }
  const meta = CALLOUT_META[callout.kind];
  const Icon = meta.icon;
  return (
    <div data-callout={callout.kind} role="note" className="not-prose text-[13.5px] leading-relaxed">
      <div data-callout-title="" className="mb-1 flex items-center gap-1.5 text-xs font-semibold">
        <Icon className="size-3.5 shrink-0" aria-hidden="true" />
        <span>{meta.label}</span>
      </div>
      <div className="prose prose-sm prose-neutral max-w-none dark:prose-invert [&>p]:my-1">
        {callout.body}
      </div>
    </div>
  );
}

function MarkdownImage({ src, alt, className, ...props }: ComponentProps<typeof defaultComponents.img>) {
  const [open, setOpen] = useState(false);
  if (!src) {
    return <defaultComponents.img src={src} alt={alt} className={className} {...props} />;
  }
  return (
    <span className="relative my-2 inline-block max-w-full align-bottom">
      <button
        type="button"
        onClick={() => setOpen(true)}
        aria-label={alt ? `放大查看图片：${alt}` : "放大查看图片"}
        className="block max-w-full cursor-zoom-in overflow-hidden rounded-lg border border-border/70 bg-card transition-opacity hover:opacity-95"
      >
        <img
          src={src}
          alt={alt ?? ""}
          loading="lazy"
          className={className ?? "max-h-96 w-auto max-w-full object-contain"}
        />
      </button>
      {open && (
        <Lightbox
          open={open}
          close={() => setOpen(false)}
          slides={[{ src, alt: alt ?? "", download: true }]}
          plugins={IMAGE_LIGHTBOX_PLUGINS}
          carousel={{ finite: true }}
          render={IMAGE_LIGHTBOX_RENDER}
          zoom={{ maxZoomPixelRatio: 5, scrollToZoom: true }}
        />
      )}
    </span>
  );
}

const MARKDOWN_COMPONENTS: Components = {
  blockquote: MarkdownBlockquote,
  img: MarkdownImage,
};

export function MarkdownContent({
  content,
  streaming = false,
}: {
  content: string;
  streaming?: boolean;
}) {
  const isDark = useDocumentDarkMode();

  const mermaidOptions = useMemo<MermaidOptions>(
    () => ({
      config: {
        theme: isDark ? "dark" : "neutral",
        fontFamily: "var(--font-sans)",
        themeVariables: isDark
          ? {
              darkMode: true,
              background: "#18181b",
              primaryColor: "#27272a",
              primaryTextColor: "#fafafa",
              primaryBorderColor: "#52525b",
              lineColor: "#a1a1aa",
            }
          : {
              background: "#ffffff",
              primaryColor: "#f4f4f5",
              primaryTextColor: "#0a0a0b",
              primaryBorderColor: "#a1a1aa",
              lineColor: "#52525b",
            },
      },
      errorComponent: MermaidErrorFallback,
    }),
    [isDark],
  );

  return (
    <div className="prose prose-sm prose-neutral max-w-none leading-[1.72] text-[14.5px] text-foreground dark:prose-invert prose-headings:font-semibold prose-headings:tracking-tight prose-a:underline-offset-4 prose-code:before:content-none prose-code:after:content-none prose-pre:my-0 prose-pre:bg-transparent prose-pre:p-0 prose-pre:text-foreground">
      <Streamdown
        plugins={plugins}
        components={MARKDOWN_COMPONENTS}
        mermaid={mermaidOptions}
        translations={STREAMDOWN_TRANSLATIONS}
        icons={STREAMDOWN_ICONS}
        controls={STREAMDOWN_CONTROLS}
        codeBlockRawLanguages={CODE_BLOCK_RAW_LANGUAGES}
        animated={streaming ? { animation: "fadeIn", duration: 140, sep: "word" } : false}
        caret={streaming ? "circle" : undefined}
        isAnimating={streaming}
        mode={streaming ? "streaming" : "static"}
      >
        {content}
      </Streamdown>
    </div>
  );
}
