import { useMemo } from "react";
import FileViewer from "@file-viewer/react";
import { registerFileViewerRtfLoader } from "@file-viewer/renderer-word";
import "virtual:file-viewer-renderers";

import { useDocumentDarkMode } from "@/hooks/useTheme";

registerFileViewerRtfLoader(() => import("rtf.js"));

/** Office 文件交给同一预览库解析，原件不上传到第三方服务。 */
export default function OfficePreview({ file }: { file: File }) {
  const dark = useDocumentDarkMode();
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
        surfaceBackground: dark ? "#131312" : "#F3F2EE",
      },
    }),
    [dark],
  );

  return <FileViewer file={file} options={options} className="h-full w-full min-h-0" />;
}
