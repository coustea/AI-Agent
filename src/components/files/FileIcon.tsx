// FileIcon.tsx 复用 @iconify-icons/vscode-icons 按扩展名映射离线文件图标。
import { Icon } from "@iconify/react/dist/offline";
import defaultFileIcon from "@iconify-icons/vscode-icons/default-file";
import audioIcon from "@iconify-icons/vscode-icons/file-type-audio";
import cIcon from "@iconify-icons/vscode-icons/file-type-c";
import cppIcon from "@iconify-icons/vscode-icons/file-type-cpp";
import cssIcon from "@iconify-icons/vscode-icons/file-type-css";
import csvIcon from "@iconify-icons/vscode-icons/file-type-csv";
import diffIcon from "@iconify-icons/vscode-icons/file-type-diff";
import dotenvIcon from "@iconify-icons/vscode-icons/file-type-dotenv";
import excalidrawIcon from "@iconify-icons/vscode-icons/file-type-excalidraw";
import excelIcon from "@iconify-icons/vscode-icons/file-type-excel";
import goIcon from "@iconify-icons/vscode-icons/file-type-go";
import htmlIcon from "@iconify-icons/vscode-icons/file-type-html";
import imageIcon from "@iconify-icons/vscode-icons/file-type-image";
import iniIcon from "@iconify-icons/vscode-icons/file-type-ini";
import javaIcon from "@iconify-icons/vscode-icons/file-type-java";
import jsIcon from "@iconify-icons/vscode-icons/file-type-js-official";
import jsonIcon from "@iconify-icons/vscode-icons/file-type-json";
import kotlinIcon from "@iconify-icons/vscode-icons/file-type-kotlin";
import lessIcon from "@iconify-icons/vscode-icons/file-type-less";
import logIcon from "@iconify-icons/vscode-icons/file-type-log";
import mermaidIcon from "@iconify-icons/vscode-icons/file-type-mermaid";
import pdfIcon from "@iconify-icons/vscode-icons/file-type-pdf2";
import phpIcon from "@iconify-icons/vscode-icons/file-type-php";
import powerpointIcon from "@iconify-icons/vscode-icons/file-type-powerpoint";
import pythonIcon from "@iconify-icons/vscode-icons/file-type-python";
import reactJsIcon from "@iconify-icons/vscode-icons/file-type-reactjs";
import reactTsIcon from "@iconify-icons/vscode-icons/file-type-reactts";
import rubyIcon from "@iconify-icons/vscode-icons/file-type-ruby";
import rustIcon from "@iconify-icons/vscode-icons/file-type-rust";
import scssIcon from "@iconify-icons/vscode-icons/file-type-scss";
import shellIcon from "@iconify-icons/vscode-icons/file-type-shell";
import sqlIcon from "@iconify-icons/vscode-icons/file-type-sql";
import svgIcon from "@iconify-icons/vscode-icons/file-type-svg";
import swiftIcon from "@iconify-icons/vscode-icons/file-type-swift";
import textIcon from "@iconify-icons/vscode-icons/file-type-text";
import tomlIcon from "@iconify-icons/vscode-icons/file-type-toml";
import tsIcon from "@iconify-icons/vscode-icons/file-type-typescript-official";
import videoIcon from "@iconify-icons/vscode-icons/file-type-video";
import vueIcon from "@iconify-icons/vscode-icons/file-type-vue";
import wordIcon from "@iconify-icons/vscode-icons/file-type-word";
import xmlIcon from "@iconify-icons/vscode-icons/file-type-xml";
import yamlIcon from "@iconify-icons/vscode-icons/file-type-yaml-official";
import { FileText } from "lucide-react";

import { getExtension } from "@/lib/files";

type IconData = typeof defaultFileIcon;

function mapExts(exts: readonly string[], icon: IconData): Record<string, IconData> {
  return Object.fromEntries(exts.map((ext) => [ext, icon]));
}

const EXT_ICON_MAP: Record<string, IconData> = {
  ".pdf": pdfIcon,
  ...mapExts([".doc", ".docx", ".docm", ".dot", ".dotx", ".odt", ".rtf"], wordIcon),
  ...mapExts([".ppt", ".pot", ".pptx", ".pptm", ".potx", ".potm", ".ppsx", ".ppsm", ".odp"], powerpointIcon),
  ...mapExts([".xls", ".xlsx", ".xlsm", ".xlsb", ".ods"], excelIcon),
  ...mapExts([".csv", ".tsv"], csvIcon),
  ".excalidraw": excalidrawIcon,
  ...mapExts([".mmd", ".mermaid"], mermaidIcon),
  ".svg": svgIcon,
  ...mapExts([".mp4", ".webm", ".mov", ".m4v", ".mkv", ".avi", ".flv", ".mpeg", ".mpg", ".m2ts", ".mts", ".ogv"], videoIcon),
  ...mapExts([".mp3", ".wav", ".m4a", ".ogg", ".flac", ".aac", ".opus"], audioIcon),
  ...mapExts([".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"], imageIcon),
  ...mapExts([".js", ".mjs", ".cjs"], jsIcon),
  ...mapExts([".html", ".htm"], htmlIcon),
  ...mapExts([".c", ".h"], cIcon),
  ...mapExts([".cpp", ".hpp"], cppIcon),
  ...mapExts([".sh", ".bash", ".zsh"], shellIcon),
  ...mapExts([".yaml", ".yml"], yamlIcon),
  ".go": goIcon,
  ".py": pythonIcon,
  ".ts": tsIcon,
  ".tsx": reactTsIcon,
  ".jsx": reactJsIcon,
  ".json": jsonIcon,
  ".css": cssIcon,
  ".scss": scssIcon,
  ".less": lessIcon,
  ".java": javaIcon,
  ".kt": kotlinIcon,
  ".rs": rustIcon,
  ".rb": rubyIcon,
  ".php": phpIcon,
  ".swift": swiftIcon,
  ".vue": vueIcon,
  ".sql": sqlIcon,
  ".toml": tomlIcon,
  ".xml": xmlIcon,
  ".diff": diffIcon,
  ".ini": iniIcon,
  ".env": dotenvIcon,
  ".log": logIcon,
  ".txt": textIcon,
};

export function FileIcon({
  filename,
  className = "size-4 shrink-0",
}: {
  filename: string;
  className?: string;
}) {
  const ext = getExtension(filename);
  if (ext === ".md" || ext === ".mdx") {
    return <FileText className={className} aria-hidden="true" />;
  }
  return <Icon icon={EXT_ICON_MAP[ext] ?? defaultFileIcon} className={className} aria-hidden="true" />;
}
