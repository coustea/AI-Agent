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

import { getExtension } from "@/lib/files";
import { cn } from "@/lib/utils";

const EXT_ICON_MAP: Record<string, typeof defaultFileIcon> = {
  ".pdf": pdfIcon,
  ".doc": wordIcon,
  ".docx": wordIcon,
  ".docm": wordIcon,
  ".dot": wordIcon,
  ".dotx": wordIcon,
  ".odt": wordIcon,
  ".rtf": wordIcon,
  ".ppt": powerpointIcon,
  ".pot": powerpointIcon,
  ".pptx": powerpointIcon,
  ".pptm": powerpointIcon,
  ".potx": powerpointIcon,
  ".potm": powerpointIcon,
  ".ppsx": powerpointIcon,
  ".ppsm": powerpointIcon,
  ".odp": powerpointIcon,
  ".xls": excelIcon,
  ".xlsx": excelIcon,
  ".xlsm": excelIcon,
  ".xlsb": excelIcon,
  ".ods": excelIcon,
  ".csv": csvIcon,
  ".tsv": csvIcon,
  ".excalidraw": excalidrawIcon,
  ".mmd": mermaidIcon,
  ".mermaid": mermaidIcon,
  ".svg": svgIcon,
  ".mp4": videoIcon,
  ".webm": videoIcon,
  ".mov": videoIcon,
  ".m4v": videoIcon,
  ".mkv": videoIcon,
  ".avi": videoIcon,
  ".flv": videoIcon,
  ".mpeg": videoIcon,
  ".mpg": videoIcon,
  ".m2ts": videoIcon,
  ".mts": videoIcon,
  ".ogv": videoIcon,
  ".mp3": audioIcon,
  ".wav": audioIcon,
  ".m4a": audioIcon,
  ".ogg": audioIcon,
  ".flac": audioIcon,
  ".aac": audioIcon,
  ".opus": audioIcon,
  ".png": imageIcon,
  ".jpg": imageIcon,
  ".jpeg": imageIcon,
  ".webp": imageIcon,
  ".gif": imageIcon,
  ".bmp": imageIcon,
  ".go": goIcon,
  ".py": pythonIcon,
  ".ts": tsIcon,
  ".tsx": reactTsIcon,
  ".js": jsIcon,
  ".mjs": jsIcon,
  ".cjs": jsIcon,
  ".jsx": reactJsIcon,
  ".json": jsonIcon,
  ".html": htmlIcon,
  ".htm": htmlIcon,
  ".css": cssIcon,
  ".scss": scssIcon,
  ".less": lessIcon,
  ".java": javaIcon,
  ".kt": kotlinIcon,
  ".c": cIcon,
  ".h": cIcon,
  ".cpp": cppIcon,
  ".hpp": cppIcon,
  ".rs": rustIcon,
  ".rb": rubyIcon,
  ".php": phpIcon,
  ".swift": swiftIcon,
  ".vue": vueIcon,
  ".sh": shellIcon,
  ".bash": shellIcon,
  ".zsh": shellIcon,
  ".sql": sqlIcon,
  ".yaml": yamlIcon,
  ".yml": yamlIcon,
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
    return (
      <svg
        viewBox="0 0 24 24"
        fill="none"
        className={cn("text-foreground", className)}
        aria-hidden="true"
      >
        <rect
          x="2"
          y="4"
          width="20"
          height="16"
          rx="3"
          stroke="currentColor"
          strokeWidth="1.75"
        />
        <path
          d="M5.5 15V9l3 3.5L11.5 9v6M16.5 9v6m0 0-2.2-2.2m2.2 2.2 2.2-2.2"
          stroke="currentColor"
          strokeWidth="1.65"
          strokeLinecap="round"
          strokeLinejoin="round"
        />
      </svg>
    );
  }
  const icon = EXT_ICON_MAP[ext] ?? defaultFileIcon;
  return <Icon icon={icon} className={className} aria-hidden="true" />;
}
