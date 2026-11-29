import { useMemo } from "react";
import { PDFViewer } from "@embedpdf/viewer-react";

import { useDocumentDarkMode } from "@/components/workspace/previews/PreviewStatus";

export interface PdfPreviewProps {
  file: File;
}

const PDF_FEATURES = {
  "documents.open": false,
  "documents.tabs": false,
} as const;

export default function PdfPreview({ file }: PdfPreviewProps) {
  const isDark = useDocumentDarkMode();

  const theme = useMemo(
    () => ({
      preference: isDark ? ("dark" as const) : ("light" as const),
      light: { accent: "#0a0a0b" },
      dark: { accent: "#fafafa" },
    }),
    [isDark],
  );

  return (
    <div className="h-full w-full overflow-hidden rounded-xl border border-border bg-sidebar">
      <PDFViewer
        src={file}
        readOnly
        locale="auto"
        features={PDF_FEATURES}
        theme={theme}
        warnBeforeLeaving={false}
        style={{ width: "100%", height: "100%", display: "block" }}
      />
    </div>
  );
}
