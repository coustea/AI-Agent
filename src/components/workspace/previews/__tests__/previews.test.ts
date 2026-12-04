import { describe, expect, it } from "vitest";

import {
  formatMediaTime,
  NATIVE_MEDIA_MAX_BYTES,
  shouldUseNativeMedia,
} from "@/components/workspace/previews/MediaPreview";
import { isPptxExtension } from "@/lib/files";

describe("workspace preview helpers", () => {
  it("detects modern OOXML presentation extensions while leaving legacy ppt untouched", () => {
    expect(isPptxExtension("HTTP2-多路复用与队头阻塞.pptx")).toBe(true);
    expect(isPptxExtension("DECK.PPSX")).toBe(true);
    expect(isPptxExtension("template.potx")).toBe(true);
    expect(isPptxExtension("legacy.ppt")).toBe(false);
    expect(isPptxExtension("notes.docx")).toBe(false);
  });

  it("routes standard mp4 and audio under 100MB to native media playback", () => {
    expect(shouldUseNativeMedia("HTTP2-动画视频.mp4", 1_610_000)).toBe(true);
    expect(shouldUseNativeMedia("lecture.MP3", 4_200_000)).toBe(true);
    expect(shouldUseNativeMedia("clip.webm", NATIVE_MEDIA_MAX_BYTES)).toBe(true);
    expect(shouldUseNativeMedia("huge.mp4", NATIVE_MEDIA_MAX_BYTES + 1)).toBe(false);
    expect(shouldUseNativeMedia("archive.mkv", 2_000_000)).toBe(false);
  });

  it("formats media timestamps safely across edge cases", () => {
    expect(formatMediaTime(0)).toBe("00:00");
    expect(formatMediaTime(65)).toBe("01:05");
    expect(formatMediaTime(3661)).toBe("1:01:01");
    expect(formatMediaTime(Number.NaN)).toBe("00:00");
    expect(formatMediaTime(-3)).toBe("00:00");
  });
});
