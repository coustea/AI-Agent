// OfficePreview.tsx 基于 @file-viewer/react 原生 1:1 渲染 Word/PPTX/Excel/CSV/RTF，零多余边框与顶栏。
import { useMemo, type CSSProperties } from "react";
import FileViewer from "@file-viewer/react";
import { registerFileViewerRtfLoader } from "@file-viewer/renderer-word";
import "virtual:file-viewer-renderers";

import { useTheme } from "@/hooks/useTheme";
import { classifyFile } from "@/lib/files";

registerFileViewerRtfLoader(() => import("rtf.js"));

const LIGHT_VIEWER_VARS = {
  "--file-viewer-bg": "#FAF9F5",
  "--file-viewer-content-bg": "#FAF9F5",
  "--file-viewer-text": "#141413",
  "--file-viewer-muted": "#5E5D59",
  "--file-viewer-font": '13px/1.5 var(--font-sans)',
  "--file-viewer-border": "transparent",
  "--file-viewer-toolbar-bg": "rgba(255, 255, 255, 0.84)",
  "--file-viewer-toolbar-border": "transparent",
  "--file-viewer-toolbar-shadow": "0 8px 24px -8px rgba(20, 20, 19, 0.14)",
  "--file-viewer-group-bg": "transparent",
  "--file-viewer-group-border": "transparent",
  "--file-viewer-button-color": "#4A4945",
  "--file-viewer-button-hover-bg": "rgba(193, 95, 60, 0.12)",
  "--file-viewer-button-hover-color": "#C15F3C",
  "--file-viewer-button-disabled-color": "#B8B5AA",
  "--file-viewer-focus-ring": "rgba(193, 95, 60, 0.24)",
} as CSSProperties;

const DARK_VIEWER_VARS = {
  "--file-viewer-bg": "#262624",
  "--file-viewer-content-bg": "#262624",
  "--file-viewer-text": "#FAF9F5",
  "--file-viewer-muted": "#A6A49B",
  "--file-viewer-font": '13px/1.5 var(--font-sans)',
  "--file-viewer-border": "transparent",
  "--file-viewer-toolbar-bg": "rgba(48, 48, 46, 0.88)",
  "--file-viewer-toolbar-border": "transparent",
  "--file-viewer-toolbar-shadow": "0 12px 32px -10px rgba(0, 0, 0, 0.55)",
  "--file-viewer-group-bg": "transparent",
  "--file-viewer-group-border": "transparent",
  "--file-viewer-button-color": "#D6D4CC",
  "--file-viewer-button-hover-bg": "rgba(229, 140, 109, 0.16)",
  "--file-viewer-button-hover-color": "#E58C6D",
  "--file-viewer-button-disabled-color": "#64625C",
  "--file-viewer-focus-ring": "rgba(229, 140, 109, 0.28)",
} as CSSProperties;

/** Office（Word / Excel / PPT / PPTX / CSV / RTF 等）直接以 1:1 原生尺度展示，仅保留右下角极简无边框缩放胶囊。 */
export default function OfficePreview({ file }: { file: File }) {
  const { isDark: dark } = useTheme();
  const isSlides = classifyFile(file.name) === "slides";

  const options = useMemo(
    () => ({
      theme: dark ? ("dark" as const) : ("light" as const),
      locale: "zh-CN" as const,
      toolbar: {
        position: "bottom-right" as const,
        download: false,
        theme: false,
        exportHtml: false,
        print: false,
        search: false,
        zoom: true,
      },
      // Word/表格默认 1:1 (100%) 清晰阅读；PPTX 课件按宽铺满至最高 1:1
      fit: isSlides
        ? { mode: "width" as const, resize: "until-interaction" as const, padding: 12, maxScale: 1 }
        : { mode: "actual" as const, resize: "initial" as const, padding: 0 },
      ui: {
        density: "compact" as const,
        surfaceBackground: dark ? "#262624" : "#FAF9F5",
      },
    }),
    [dark, isSlides],
  );

  return (
    <FileViewer
      file={file}
      options={options}
      style={dark ? DARK_VIEWER_VARS : LIGHT_VIEWER_VARS}
      className="h-full w-full min-h-0"
    />
  );
}
