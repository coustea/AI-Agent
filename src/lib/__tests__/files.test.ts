// files.test.ts 验证文件类型注册、上传校验及附件名额上限准入规则。
import { describe, expect, it } from "vitest";

import {
  canAttachWithinLimit,
  classifyFile,
  fileFormatLabel,
  formatBytes,
  previewModeOf,
  validateAttachmentFile,
  validateKnowledgeFile,
} from "@/lib/files";

describe("file helpers and attachment validation", () => {
  it("validates supported extensions and size cap", () => {
    const okPdf = new File(["hello"], "notes.pdf", { type: "application/pdf" });
    expect(validateAttachmentFile(okPdf)).toBeNull();
    expect(validateKnowledgeFile(okPdf)).toBeNull();

    const okCode = new File(["print(1)"], "demo.py", { type: "text/x-python" });
    expect(validateAttachmentFile(okCode)).toBeNull();
    expect(validateKnowledgeFile(okCode)).toBeNull();

    const okXlsx = new File(["xlsx"], "scores.xlsx");
    expect(validateAttachmentFile(okXlsx)).toBeNull();
    expect(validateKnowledgeFile(okXlsx)).toBeNull();

    const okPptx = new File(["pptx"], "brief.pptx");
    expect(validateAttachmentFile(okPptx)).toBeNull();
    expect(validateKnowledgeFile(okPptx)).toBeNull();

    const okImg = new File(["img"], "photo.png", { type: "image/png" });
    expect(validateAttachmentFile(okImg)).toBeNull();
    expect(validateKnowledgeFile(okImg)).toContain("不支持图片");

    const badExe = new File(["bin"], "app.exe");
    expect(validateAttachmentFile(badExe)).toContain(".pdf");

    const huge = new File([new Uint8Array(11 * 1024 * 1024)], "big.md");
    expect(validateAttachmentFile(huge)).toContain("10 MB");
    expect(validateKnowledgeFile(huge)).toContain("10 MB");
  });

  it("classifies files and preview modes from one registry", () => {
    expect(classifyFile("deck.pptx")).toBe("slides");
    expect(classifyFile("flow.excalidraw")).toBe("diagram");
    expect(classifyFile("chart.svg")).toBe("diagram");
    expect(classifyFile("lesson.mp4")).toBe("video");
    expect(classifyFile("lecture.mp3")).toBe("video");
    expect(classifyFile("main.rs")).toBe("code");
    expect(classifyFile("photo.png")).toBe("image");

    expect(previewModeOf("lesson.mp4")).toBe("video");
    expect(previewModeOf("lecture.mp3")).toBe("audio");
    expect(previewModeOf("summary.md")).toBe("markdown");
    expect(previewModeOf("notes.pdf")).toBe("pdf");
    expect(previewModeOf("report.docx")).toBe("office");
    expect(previewModeOf("legacy.doc")).toBe("office");
    expect(previewModeOf("legacy.ppt")).toBe("office");
    expect(previewModeOf("legacy.xls")).toBe("office");
    expect(previewModeOf("notes.odt")).toBe("office");
    expect(previewModeOf("notes.rtf")).toBe("office");
    expect(previewModeOf("movie.mkv")).toBe("video");
    expect(previewModeOf("movie.avi")).toBe("video");
    expect(previewModeOf("deck.pptx")).toBe("office");
    expect(previewModeOf("metrics.xlsx")).toBe("office");
    expect(previewModeOf("data.csv")).toBe("office");
    expect(previewModeOf("chart.svg")).toBe("svg");
    expect(previewModeOf("index.html")).toBe("html");
    expect(previewModeOf("App.tsx")).toBe("code");
    expect(previewModeOf("flow.excalidraw")).toBe("code");
    expect(previewModeOf("readme.txt")).toBe("text");
    expect(previewModeOf("archive.zip")).toBe("none");
    expect(formatBytes(2048)).toBe("2.0 KB");
  });

  it("admits duplicate references but rejects a sixth distinct attachment", () => {
    const five = new Set(["a", "b", "c", "d", "e"]);
    expect(canAttachWithinLimit(five, "a")).toBe(true);
    expect(canAttachWithinLimit(five, "f")).toBe(false);
    expect(canAttachWithinLimit(new Set(["a", "b", "c", "d"]), "f")).toBe(true);
  });

  it("formats distinct labels for different file types", () => {
    expect(fileFormatLabel("notes.pdf")).toBe("PDF");
    expect(fileFormatLabel("report.docx")).toBe("DOCX");
    expect(fileFormatLabel("guide.md")).toBe("Markdown");
    expect(fileFormatLabel("deck.pptx")).toBe("PPTX");
    expect(fileFormatLabel("benchmark.xlsx")).toBe("XLSX");
    expect(fileFormatLabel("demo.mp4")).toBe("MP4");
    expect(fileFormatLabel("arch.excalidraw")).toBe("Excalidraw");
    expect(fileFormatLabel("diagram.png")).toBe("PNG");
    expect(fileFormatLabel("main.go")).toBe("GO");
    expect(fileFormatLabel("readme.txt")).toBe("TXT");
  });
});
