// PdfPreview.tsx 基于 @embedpdf/viewer-react 默认以 1:1 (100%) 尺度渲染 PDF，彻底去除多余边框与重复按钮。
import { useMemo } from "react";
import { PDFViewer } from "@embedpdf/viewer-react";

import { useTheme } from "@/hooks/useTheme";

interface PdfPreviewProps {
  file: File;
}

const PDF_FEATURES = {
  "documents.open": false,
  "documents.tabs": false,
  "documents.download": false,
  "documents.print": false,
  snapshots: false,
  annotations: false,
  forms: false,
  signatures: false,
  redaction: false,
  measurement: false,
} as const;

const PDF_PLUGINS = {
  stage: {
    zoom: { level: 1 },
  },
} as const;

export default function PdfPreview({ file }: PdfPreviewProps) {
  const { isDark } = useTheme();

  const theme = useMemo(
    () => ({
      preference: isDark ? ("dark" as const) : ("light" as const),
      tokens: {
        radius: "10px",
        font: 'Inter, -apple-system, BlinkMacSystemFont, "PingFang SC", sans-serif',
      },
      light: {
        accent: "#C15F3C",
        background: "#FAF9F5",
        surface: "#FAF9F5",
        "surface-raised": "#FFFFFF",
        text: "#141413",
        "text-muted": "#5E5D59",
        border: "transparent",
        hover: "rgba(20, 20, 19, 0.045)",
        canvas: "#FAF9F5",
        "page-background": "#FFFFFF",
        "page-shadow": "0 4px 20px -6px rgba(20, 20, 19, 0.09)",
        tooltip: "#141413",
        "tooltip-text": "#FAF9F5",
      },
      dark: {
        accent: "#E58C6D",
        background: "#262624",
        surface: "#262624",
        "surface-raised": "#30302E",
        text: "#FAF9F5",
        "text-muted": "#A6A49B",
        border: "transparent",
        hover: "rgba(255, 255, 255, 0.06)",
        canvas: "#262624",
        "page-background": "#FFFFFF",
        "page-shadow": "0 10px 28px -8px rgba(0, 0, 0, 0.45)",
        tooltip: "#FAF9F5",
        "tooltip-text": "#141413",
      },
    }),
    [isDark],
  );

  return (
    <div className="h-full w-full overflow-hidden bg-background">
      <PDFViewer
        src={file}
        readOnly
        locale="auto"
        features={PDF_FEATURES}
        plugins={PDF_PLUGINS}
        theme={theme}
        warnBeforeLeaving={false}
        style={{ width: "100%", height: "100%", display: "block" }}
      />
    </div>
  );
}
