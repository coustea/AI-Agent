import { useMemo } from "react";
import FileViewer from "@file-viewer/react";
import { registerFileViewerRtfLoader } from "@file-viewer/renderer-word";
import "virtual:file-viewer-renderers";

import { useTheme } from "@/hooks/useTheme";

registerFileViewerRtfLoader(() => import("rtf.js"));

/** Office（Word / Excel / PPT / PPTX / CSV / RTF 等）统一交由 @file-viewer/react 本地解析渲染。 */
export default function OfficePreview({ file }: { file: File }) {
  const { isDark: dark } = useTheme();
  const options = useMemo(
    () => ({
      theme: dark ? ("dark" as const) : ("light" as const),
      locale: "zh-CN" as const,
      toolbar: {
        position: "top-center" as const,
        download: false,
        theme: false,
        exportHtml: false,
        print: false,
        zoom: true,
        search: true,
      },
      ui: {
        density: "compact" as const,
        surfaceBackground: dark ? "#1F1E1D" : "#F5F4EE",
      },
    }),
    [dark],
  );

  return <FileViewer file={file} options={options} className="h-full w-full min-h-0" />;
}
