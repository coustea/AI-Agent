import { useEffect, useMemo, useState } from "react";
import { languages } from "@codemirror/language-data";
import { githubDark, githubLight } from "@uiw/codemirror-theme-github";
import CodeMirror, { EditorView, type Extension } from "@uiw/react-codemirror";

import { CopyButton } from "@/components/chat/CopyButton";
import { useDocumentDarkMode } from "@/components/workspace/previews/PreviewStatus";

export interface CodePreviewProps {
  code: string;
  filename: string;
}

function findLanguageDescription(filename: string) {
  const base = filename.split("/").pop() ?? filename;
  const dotIdx = base.lastIndexOf(".");
  const ext = dotIdx >= 0 ? base.slice(dotIdx + 1).toLowerCase() : "";
  const lookupExt = ext === "excalidraw" ? "json" : ext;

  for (const desc of languages) {
    if (desc.filename && desc.filename.test(base)) return desc;
  }
  if (lookupExt) {
    for (const desc of languages) {
      if (desc.extensions.some((candidate) => candidate.toLowerCase() === lookupExt)) {
        return desc;
      }
    }
  }
  return null;
}

export default function CodePreview({ code, filename }: CodePreviewProps) {
  const isDark = useDocumentDarkMode();
  const [langExtension, setLangExtension] = useState<Extension | null>(null);

  useEffect(() => {
    let active = true;
    const matched = findLanguageDescription(filename);
    if (!matched) {
      setLangExtension(null);
      return;
    }

    void matched
      .load()
      .then((support) => {
        if (active) setLangExtension(support);
      })
      .catch(() => {
        if (active) setLangExtension(null);
      });

    return () => {
      active = false;
    };
  }, [filename]);

  const extensions = useMemo(() => {
    const list: Extension[] = [
      EditorView.editable.of(false),
      EditorView.theme({
        "&": { height: "100%", fontSize: "13px", fontFamily: "var(--font-mono)" },
        ".cm-scroller": { overflow: "auto", fontFamily: "var(--font-mono)", lineHeight: "1.6" },
        ".cm-gutters": { borderRight: "1px solid var(--border)" },
      }),
    ];
    if (langExtension) list.push(langExtension);
    return list;
  }, [langExtension]);

  return (
    <div className="relative h-full overflow-hidden rounded-xl border border-border bg-card">
      <div className="absolute top-2 right-3 z-10 rounded-md border border-border bg-card/90 backdrop-blur-xs">
        <CopyButton text={code} label="复制代码" />
      </div>
      <CodeMirror
        value={code}
        height="100%"
        className="h-full"
        readOnly
        editable={false}
        theme={isDark ? githubDark : githubLight}
        extensions={extensions}
        basicSetup={{
          lineNumbers: true,
          foldGutter: true,
          highlightActiveLine: false,
          highlightActiveLineGutter: false,
          searchKeymap: true,
          defaultKeymap: true,
        }}
      />
    </div>
  );
}
