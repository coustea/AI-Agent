// files.ts 维护前后端一致的文件扩展名/预览注册表、上传校验与附件名额约束。
import { fetchAuthenticatedBlob } from "@/lib/api";

/** 与后端 storage/files.py 完全对齐的非图片文档与代码扩展名白名单（供个人知识库与对话附件共用）。 */
export const ALLOWED_DOCUMENT_EXTS = [
  ".pdf",
  ".docx",
  ".doc",
  ".xlsx",
  ".pptx",
  ".md",
  ".txt",
  ".log",
  ".csv",
  ".json",
  ".yaml",
  ".yml",
  ".toml",
  ".ini",
  ".xml",
  ".py",
  ".go",
  ".js",
  ".ts",
  ".sql",
] as const;

/** 与后端 storage/files.py 对齐的图片附件扩展名白名单。 */
const ALLOWED_IMAGE_EXTS = [
  ".png",
  ".jpg",
  ".jpeg",
  ".webp",
  ".gif",
] as const;

/** 对话附件允许上传的全部扩展名（文档/代码 + 图片）。 */
export const ALLOWED_ATTACHMENT_EXTS = [
  ...ALLOWED_DOCUMENT_EXTS,
  ...ALLOWED_IMAGE_EXTS,
] as const;

const ALLOWED_DOCUMENT_EXT_SET: ReadonlySet<string> = new Set(ALLOWED_DOCUMENT_EXTS);
const ALLOWED_ATTACHMENT_EXT_SET: ReadonlySet<string> = new Set(ALLOWED_ATTACHMENT_EXTS);
const MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024;
export const MAX_ATTACHMENTS_PER_MESSAGE = 5;

/** 判断再插入指定附件 ID 后是否仍满足单条消息不同附件上限；同一 ID 的重复引用不占新名额。 */
export function canAttachWithinLimit(
  attachmentIds: ReadonlySet<string>,
  attachmentId: string,
): boolean {
  return attachmentIds.has(attachmentId) || attachmentIds.size < MAX_ATTACHMENTS_PER_MESSAGE;
}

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
  | "html"
  | "code"
  | "text"
  | "none";

interface FileTypeSpec {
  category: FileCategory;
  preview: PreviewMode;
  label?: string;
}

/** 将扩展名列表映射为统一的扩展名到值注册表，避免各模块重复实现同一转换。 */
export function mapExtensions<T>(exts: readonly string[], value: T): Record<string, T> {
  return Object.fromEntries(exts.map((ext) => [ext, value]));
}

const VIDEO_EXTS = [".mp4", ".webm", ".mov", ".m4v", ".mkv", ".avi", ".flv", ".mpeg", ".mpg", ".m2ts", ".mts", ".ogv"] as const;
const AUDIO_EXTS = [".mp3", ".wav", ".m4a", ".ogg", ".flac", ".aac", ".opus"] as const;
/** 浏览器原生低延迟播放支持的视频扩展名（不含需 WASM 解码的容器）。 */
export const NATIVE_VIDEO_EXTS: ReadonlySet<string> = new Set([".mp4", ".m4v", ".webm", ".mov", ".ogv"]);
/** 浏览器原生低延迟播放支持的音频扩展名，与文件类型注册表共用同一列表。 */
export const NATIVE_AUDIO_EXTS: ReadonlySet<string> = new Set(AUDIO_EXTS);

const FILE_TYPES: Record<string, FileTypeSpec> = {
  // 文档与表格
  ...mapExtensions(
    [".doc", ".docx", ".docm", ".dot", ".dotx", ".odt", ".rtf", ".xls", ".xlsx", ".xlsm", ".xlsb", ".ods", ".csv", ".tsv"],
    { category: "document", preview: "office" },
  ),
  ".pdf": { category: "document", preview: "pdf" },
  ".md": { category: "document", preview: "markdown", label: "Markdown" },
  ...mapExtensions([".txt", ".log"], { category: "document", preview: "text" }),
  // 课件
  ...mapExtensions(
    [".ppt", ".pot", ".pptx", ".pptm", ".potx", ".potm", ".ppsx", ".ppsm", ".odp"],
    { category: "slides", preview: "office" },
  ),
  // 图解
  ".excalidraw": { category: "diagram", preview: "code", label: "Excalidraw" },
  ".svg": { category: "diagram", preview: "svg" },
  // 音视频
  ...mapExtensions(VIDEO_EXTS, { category: "video", preview: "video" }),
  ...mapExtensions(AUDIO_EXTS, { category: "video", preview: "audio" }),
  // 图片
  ...mapExtensions([".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"], { category: "image", preview: "image" }),
  // 网页与代码
  ...mapExtensions([".html", ".htm"], { category: "code", preview: "html" }),
  ...mapExtensions(
    [
      ".css", ".scss", ".less", ".json", ".py", ".js", ".jsx", ".mjs", ".cjs",
      ".ts", ".tsx", ".go", ".java", ".kt", ".c", ".cpp", ".h", ".hpp",
      ".rs", ".rb", ".php", ".swift", ".vue", ".sh", ".bash", ".zsh",
      ".sql", ".yaml", ".yml", ".toml", ".xml", ".diff", ".ini", ".env",
    ],
    { category: "code", preview: "code" },
  ),
};

export function getExtension(filename: string): string {
  const idx = filename.lastIndexOf(".");
  return idx >= 0 ? filename.slice(idx).toLowerCase() : "";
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

function validateUploadFile(
  file: File,
  allowedExts: ReadonlySet<string>,
  unsupportedHint: string,
  sizeLabel: string,
): string | null {
  const ext = getExtension(file.name);
  if (!allowedExts.has(ext)) return unsupportedHint;
  if (file.size <= 0) return "文件内容为空";
  if (file.size > MAX_ATTACHMENT_BYTES) return `${sizeLabel}不能超过 10 MB`;
  return null;
}

/** 校验对话附件格式、非空与 10 MB 体积上限。 */
export function validateAttachmentFile(file: File): string | null {
  return validateUploadFile(
    file,
    ALLOWED_ATTACHMENT_EXT_SET,
    "仅支持文档/代码（.pdf / .docx / .doc / .md / .txt / .py / .ts 等）及图片（.png / .jpg / .webp / .gif）",
    "单个附件",
  );
}

/** 校验个人知识库入库文档格式（不含图片）、非空与 10 MB 体积上限。 */
export function validateKnowledgeFile(file: File): string | null {
  return validateUploadFile(
    file,
    ALLOWED_DOCUMENT_EXT_SET,
    "仅支持文档与代码格式（.pdf / .docx / .doc / .md / .txt / .py / .ts 等），不支持图片",
    "单个文档",
  );
}

export function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

export function triggerFileDownload(url: string, filename: string): void {
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  link.remove();
}

export function downloadBlobContent(content: string, filename: string, mime: string): void {
  const objectUrl = URL.createObjectURL(new Blob([content], { type: mime }));
  triggerFileDownload(objectUrl, filename);
  window.setTimeout(() => URL.revokeObjectURL(objectUrl), 1000);
}

export async function downloadAuthenticatedFile(url: string, filename: string): Promise<void> {
  const blob = await fetchAuthenticatedBlob(url);
  const objectUrl = URL.createObjectURL(blob);
  triggerFileDownload(objectUrl, filename);
  window.setTimeout(() => URL.revokeObjectURL(objectUrl), 1000);
}
