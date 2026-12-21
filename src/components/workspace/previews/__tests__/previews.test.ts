import { describe, expect, it } from "vitest";

import {
  NATIVE_MEDIA_MAX_BYTES,
  shouldUseNativeMedia,
} from "@/components/workspace/previews/MediaPreview";
import { previewModeOf } from "@/lib/files";

describe("workspace preview helpers", () => {
  it("routes all presentation formats through the unified @file-viewer office renderer", () => {
    expect(previewModeOf("HTTP2-多路复用与队头阻塞.pptx")).toBe("office");
    expect(previewModeOf("DECK.PPSX")).toBe("office");
    expect(previewModeOf("template.potx")).toBe("office");
    expect(previewModeOf("legacy.ppt")).toBe("office");
    expect(previewModeOf("notes.docx")).toBe("office");
  });

  it("routes standard mp4 and audio under 100MB to native media playback", () => {
    expect(shouldUseNativeMedia("HTTP2-动画视频.mp4", 1_610_000)).toBe(true);
    expect(shouldUseNativeMedia("lecture.MP3", 4_200_000)).toBe(true);
    expect(shouldUseNativeMedia("clip.webm", NATIVE_MEDIA_MAX_BYTES)).toBe(true);
    expect(shouldUseNativeMedia("huge.mp4", NATIVE_MEDIA_MAX_BYTES + 1)).toBe(false);
    expect(shouldUseNativeMedia("archive.mkv", 2_000_000)).toBe(false);
  });
});
