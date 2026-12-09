import { authHeaders, parseErrorResponse } from "@/lib/api";

export const ALLOWED_ATTACHMENT_EXTS = [
  ".doc",
  ".docx",
  ".pdf",
  ".md",
  ".png",
  ".jpg",
  ".jpeg",
  ".webp",
  ".gif",
] as const;
const MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024;
export const MAX_ATTACHMENTS_PER_MESSAGE = 5;

export const MAX_INLINE_TEXT_PREVIEW_BYTES = 5 * 1024 * 1024;

export type FileCategory = "document" | "slides" | "diagram" | "video" | "image" | "code" | "other";
export type PreviewMode =
  | "image"
  | "svg"
  | "pdf"
  | "office"
  | "video"
  | "audio"
  | "markdown"
  | "mermaid"
  | "html"
  | "code"
  | "text"
  | "none";

interface FileTypeSpec {
  category: FileCategory;
  preview: PreviewMode;
  label?: string;
}

const FILE_TYPES: Record<string, FileTypeSpec> = {
  // 文档与表格
  ".doc": { category: "document", preview: "office" },
  ".docx": { category: "document", preview: "office" },
  ".docm": { category: "document", preview: "office" },
  ".dot": { category: "document", preview: "office" },
  ".dotx": { category: "document", preview: "office" },
  ".odt": { category: "document", preview: "office" },
  ".rtf": { category: "document", preview: "office" },
  ".pdf": { category: "document", preview: "pdf" },
  ".md": { category: "document", preview: "markdown", label: "Markdown" },
  ".txt": { category: "document", preview: "text" },
  ".log": { category: "document", preview: "text" },
  ".xls": { category: "document", preview: "office" },
  ".xlsx": { category: "document", preview: "office" },
  ".xlsm": { category: "document", preview: "office" },
  ".xlsb": { category: "document", preview: "office" },
  ".ods": { category: "document", preview: "office" },
  ".csv": { category: "document", preview: "office" },
  ".tsv": { category: "document", preview: "office" },
  // 课件
  ".ppt": { category: "slides", preview: "office" },
  ".pot": { category: "slides", preview: "office" },
  ".pptx": { category: "slides", preview: "office" },
  ".pptm": { category: "slides", preview: "office" },
  ".potx": { category: "slides", preview: "office" },
  ".potm": { category: "slides", preview: "office" },
  ".ppsx": { category: "slides", preview: "office" },
  ".ppsm": { category: "slides", preview: "office" },
  ".odp": { category: "slides", preview: "office" },
  // 图解
  ".excalidraw": { category: "diagram", preview: "code", label: "Excalidraw" },
  ".mmd": { category: "diagram", preview: "mermaid", label: "Mermaid" },
  ".mermaid": { category: "diagram", preview: "mermaid", label: "Mermaid" },
  ".svg": { category: "diagram", preview: "svg" },
  // 音视频
  ".mp4": { category: "video", preview: "video" },
  ".webm": { category: "video", preview: "video" },
  ".mov": { category: "video", preview: "video" },
  ".m4v": { category: "video", preview: "video" },
  ".mkv": { category: "video", preview: "video" },
  ".avi": { category: "video", preview: "video" },
  ".flv": { category: "video", preview: "video" },
  ".mpeg": { category: "video", preview: "video" },
  ".mpg": { category: "video", preview: "video" },
  ".m2ts": { category: "video", preview: "video" },
  ".mts": { category: "video", preview: "video" },
  ".ogv": { category: "video", preview: "video" },
  ".mp3": { category: "video", preview: "audio" },
  ".wav": { category: "video", preview: "audio" },
  ".m4a": { category: "video", preview: "audio" },
  ".ogg": { category: "video", preview: "audio" },
  ".flac": { category: "video", preview: "audio" },
  ".aac": { category: "video", preview: "audio" },
  ".opus": { category: "video", preview: "audio" },
  // 图片
  ".png": { category: "image", preview: "image" },
  ".jpg": { category: "image", preview: "image" },
  ".jpeg": { category: "image", preview: "image" },
  ".webp": { category: "image", preview: "image" },
  ".gif": { category: "image", preview: "image" },
  ".bmp": { category: "image", preview: "image" },
  // 网页与代码
  ".html": { category: "code", preview: "html" },
  ".htm": { category: "code", preview: "html" },
  ".css": { category: "code", preview: "code" },
  ".scss": { category: "code", preview: "code" },
  ".less": { category: "code", preview: "code" },
  ".json": { category: "code", preview: "code" },
  ".py": { category: "code", preview: "code" },
  ".js": { category: "code", preview: "code" },
  ".jsx": { category: "code", preview: "code" },
  ".mjs": { category: "code", preview: "code" },
  ".cjs": { category: "code", preview: "code" },
  ".ts": { category: "code", preview: "code" },
  ".tsx": { category: "code", preview: "code" },
  ".go": { category: "code", preview: "code" },
  ".java": { category: "code", preview: "code" },
  ".kt": { category: "code", preview: "code" },
  ".c": { category: "code", preview: "code" },
  ".cpp": { category: "code", preview: "code" },
  ".h": { category: "code", preview: "code" },
  ".hpp": { category: "code", preview: "code" },
  ".rs": { category: "code", preview: "code" },
  ".rb": { category: "code", preview: "code" },
  ".php": { category: "code", preview: "code" },
  ".swift": { category: "code", preview: "code" },
  ".vue": { category: "code", preview: "code" },
  ".sh": { category: "code", preview: "code" },
  ".bash": { category: "code", preview: "code" },
  ".zsh": { category: "code", preview: "code" },
  ".sql": { category: "code", preview: "code" },
  ".yaml": { category: "code", preview: "code" },
  ".yml": { category: "code", preview: "code" },
  ".toml": { category: "code", preview: "code" },
  ".xml": { category: "code", preview: "code" },
  ".diff": { category: "code", preview: "code" },
  ".ini": { category: "code", preview: "code" },
  ".env": { category: "code", preview: "code" },
};

export function getExtension(filename: string): string {
  const idx = filename.lastIndexOf(".");
  return idx >= 0 ? filename.slice(idx).toLowerCase() : "";
}

const PPTX_EXTENSIONS = new Set([".pptx", ".pptm", ".potx", ".potm", ".ppsx", ".ppsm"]);

export function isPptxExtension(filename: string): boolean {
  return PPTX_EXTENSIONS.has(getExtension(filename));
}

export function fileFormatLabel(filename: string): string {
  const ext = getExtension(filename);
  return FILE_TYPES[ext]?.label ?? (ext.replace(".", "").toUpperCase() || "FILE").slice(0, 6);
}

export function classifyFile(filename: string): FileCategory {
  return FILE_TYPES[getExtension(filename)]?.category ?? "other";
}

export function previewModeOf(filename: string): PreviewMode {
  return FILE_TYPES[getExtension(filename)]?.preview ?? "none";
}

export function validateAttachmentFile(file: File): string | null {
  const ext = getExtension(file.name);
  if (!ALLOWED_ATTACHMENT_EXTS.includes(ext as (typeof ALLOWED_ATTACHMENT_EXTS)[number])) {
    return `仅支持 ${ALLOWED_ATTACHMENT_EXTS.join(" / ")} 格式`;
  }
  if (file.size <= 0) {
    return "文件内容为空";
  }
  if (file.size > MAX_ATTACHMENT_BYTES) {
    return "单个附件不能超过 10 MB";
  }
  return null;
}

export function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

export function formatElapsed(ms?: number): string {
  if (ms === undefined || ms < 0) return "";
  if (ms < 1000) return `${ms} ms`;
  return `${(ms / 1000).toFixed(1)} s`;
}

const INT_FMT = new Intl.NumberFormat("zh-CN");
const SHORT_DATETIME_FMT = new Intl.DateTimeFormat("zh-CN", {
  month: "2-digit",
  day: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
});
const SHORT_TIME_FMT = new Intl.DateTimeFormat("zh-CN", {
  hour: "2-digit",
  minute: "2-digit",
});

export function formatInteger(value: number): string {
  return INT_FMT.format(value);
}

export function formatShortDateTime(iso: string): string {
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? "" : SHORT_DATETIME_FMT.format(d);
}

export function formatShortTime(iso: string): string {
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? "" : SHORT_TIME_FMT.format(d);
}

export function triggerFileDownload(url: string, filename: string): void {
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  link.remove();
}

async function fetchAuthenticated(url: string, signal?: AbortSignal): Promise<Response> {
  const res = await fetch(url, { headers: authHeaders(), signal });
  if (!res.ok) {
    throw await parseErrorResponse(res);
  }
  return res;
}

export async function fetchAuthenticatedBlob(url: string, signal?: AbortSignal): Promise<Blob> {
  return (await fetchAuthenticated(url, signal)).blob();
}

export async function fetchAuthenticatedText(url: string, signal?: AbortSignal): Promise<string> {
  return (await fetchAuthenticated(url, signal)).text();
}

export async function downloadAuthenticatedFile(url: string, filename: string): Promise<void> {
  const blob = await fetchAuthenticatedBlob(url);
  const objectUrl = URL.createObjectURL(blob);
  triggerFileDownload(objectUrl, filename);
  window.setTimeout(() => URL.revokeObjectURL(objectUrl), 1000);
}
