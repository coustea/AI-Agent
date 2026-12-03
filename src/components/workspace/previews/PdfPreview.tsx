import { useMemo } from "react";
import { PDFViewer } from "@embedpdf/viewer-react";

import { useDocumentDarkMode } from "@/hooks/useTheme";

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
      light: { accent: "#B54B2A" },
      dark: { accent: "#E07D5C" },
    }),
    [isDark],
  );

  return (
    <div className="h-full w-full overflow-hidden bg-sidebar">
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
