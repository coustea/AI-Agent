// CodePreview.tsx 基于 CodeMirror 与 language-data 按文件名按需加载只读代码高亮视图。
import { useEffect, useMemo, useState } from "react";
import { LanguageDescription } from "@codemirror/language";
import { languages } from "@codemirror/language-data";
import { githubDark, githubLight } from "@uiw/codemirror-theme-github";
import CodeMirror, { EditorView, type Extension } from "@uiw/react-codemirror";

import { CopyButton } from "@/components/chat/CopyButton";
import { useTheme } from "@/hooks/useTheme";

interface CodePreviewProps {
  code: string;
  filename: string;
}

export default function CodePreview({ code, filename }: CodePreviewProps) {
  const { isDark } = useTheme();
  const [langExtension, setLangExtension] = useState<Extension | null>(null);

  useEffect(() => {
    let active = true;
    const base = filename.split("/").pop() ?? filename;
    const lookupName = base.toLowerCase().endsWith(".excalidraw") ? "diagram.json" : base;
    const matched = LanguageDescription.matchFilename(languages, lookupName);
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
        "&": {
          height: "100%",
          fontSize: "13px",
          fontFamily: "var(--font-mono)",
          backgroundColor: "var(--background)",
        },
        ".cm-scroller": {
          overflow: "auto",
          fontFamily: "var(--font-mono)",
          lineHeight: "1.68",
          paddingTop: "8px",
          paddingBottom: "16px",
        },
        ".cm-gutters": {
          backgroundColor: "var(--background)",
          borderRight: "none",
          color: "var(--muted-foreground)",
        },
      }),
    ];
    if (langExtension) list.push(langExtension);
    return list;
  }, [langExtension]);

  return (
    <div className="relative h-full overflow-hidden bg-background">
      <div className="absolute top-3 right-4 z-10 rounded-full bg-card/85 p-0.5 shadow-floating backdrop-blur-md">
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
