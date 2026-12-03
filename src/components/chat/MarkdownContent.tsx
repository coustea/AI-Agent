import {
  Children,
  cloneElement,
  isValidElement,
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
  type StreamdownTranslations,
} from "streamdown";
import { createCodePlugin } from "@streamdown/code";
import { createMathPlugin } from "@streamdown/math";
import { cjk } from "@streamdown/cjk";

import { DiagramLightbox, MermaidDiagramBlock, SvgDiagramBlock } from "@/components/chat/DiagramBlock";

const codePlugin = createCodePlugin({
  themes: ["github-light", "github-dark"],
});

const mathPlugin = createMathPlugin({
  singleDollarTextMath: true,
});

const plugins = {
  code: codePlugin,
  math: mathPlugin,
  cjk,
  renderers: [
    { language: ["svg"], component: SvgDiagramBlock },
    { language: ["mermaid"], component: MermaidDiagramBlock },
  ],
};

const CODE_BLOCK_RAW_LANGUAGES = ["text", "txt", "ascii", "plaintext", "tree"];
const STREAMING_ANIMATION = { animation: "fadeIn", duration: 140, sep: "word" } as const;

const STREAMDOWN_TRANSLATIONS: Partial<StreamdownTranslations> = {
  close: "关闭",
  copied: "已复制",
  copyCode: "复制代码",
  copyLink: "复制链接",
  copyTable: "复制表格",
  copyTableAsCsv: "复制为 CSV",
  copyTableAsMarkdown: "复制为 Markdown",
  copyTableAsTsv: "复制为 TSV",
  downloadFile: "下载文件",
  downloadImage: "下载图片",
  downloadTable: "下载表格",
  downloadTableAsCsv: "下载为 CSV",
  downloadTableAsMarkdown: "下载为 Markdown",
  exitFullscreen: "退出全屏",
  externalLinkWarning: "即将打开外部链接，请确认链接来源可信：",
  imageNotAvailable: "图片暂不可用",
  openExternalLink: "打开外部链接",
  openLink: "打开链接",
  tableFormatCsv: "CSV",
  tableFormatMarkdown: "Markdown",
  tableFormatTsv: "TSV",
  viewFullscreen: "全屏查看",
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

function MarkdownBlockquote({ children, ...props }: ComponentProps<typeof defaultComponents.blockquote>) {
  const callout = extractCallout(children);
  if (!callout) {
    return (
      <defaultComponents.blockquote
        {...props}
        className="my-4 border-s-2 border-accent/45 ps-4 text-muted-foreground not-italic"
      >
        {children}
      </defaultComponents.blockquote>
    );
  }
  const meta = CALLOUT_META[callout.kind];
  const Icon = meta.icon;
  return (
    <div data-callout={callout.kind} role="note" className="not-prose text-[14px] leading-relaxed">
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
    <span className="relative my-3 inline-block max-w-full align-bottom">
      <button
        type="button"
        onClick={() => setOpen(true)}
        aria-label={alt ? `放大查看图片：${alt}` : "放大查看图片"}
        className="block max-w-full cursor-zoom-in overflow-hidden rounded-xl transition-opacity hover:opacity-95"
      >
        <img
          src={src}
          alt={alt ?? ""}
          loading="lazy"
          className={className ?? "max-h-96 w-auto max-w-full rounded-xl object-contain"}
        />
      </button>
      {open && (
        <DiagramLightbox
          open={open}
          onClose={() => setOpen(false)}
          src={src}
          alt={alt ?? ""}
          download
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
  return (
    <div className="prose prose-sm prose-neutral max-w-none leading-[1.78] text-[15px] text-foreground dark:prose-invert prose-headings:font-serif prose-headings:font-semibold prose-headings:tracking-[-0.015em] prose-a:text-accent prose-a:decoration-accent/40 prose-a:underline-offset-4 hover:prose-a:decoration-accent prose-code:before:content-none prose-code:after:content-none prose-pre:my-0 prose-pre:bg-transparent prose-pre:p-0 prose-pre:text-foreground">
      <Streamdown
        plugins={plugins}
        components={MARKDOWN_COMPONENTS}
        translations={STREAMDOWN_TRANSLATIONS}
        icons={STREAMDOWN_ICONS}
        controls={STREAMDOWN_CONTROLS}
        codeBlockRawLanguages={CODE_BLOCK_RAW_LANGUAGES}
        animated={streaming ? STREAMING_ANIMATION : false}
        isAnimating={streaming}
        mode={streaming ? "streaming" : "static"}
      >
        {content}
      </Streamdown>
    </div>
  );
}
