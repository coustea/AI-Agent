import { afterEach, describe, expect, it, vi } from "vitest";
import { api } from "@/lib/api";

const attachment = { id: "original", filename: "原名.md", kind: "text", mime: "text/markdown", size: 3, text_length: 0, extract_error: "", download_url: "/download" };
const digest = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad";
const response = (data: unknown) => new Response(JSON.stringify({ code: 0, data }));
afterEach(() => vi.unstubAllGlobals());

describe("attachment hash lookup", () => {
  it("reuses the original attachment without transmitting file bytes", async () => {
    const fetch = vi.fn().mockResolvedValue(response({ attachment }));
    vi.stubGlobal("fetch", fetch);
    expect(await api.uploadAttachment("conversation", new File(["abc"], "新名.MD"))).toEqual(attachment);
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(fetch.mock.calls[0][0]).toBe("/api/v1/attachments/lookup");
    expect(JSON.parse(fetch.mock.calls[0][1].body)).toEqual({ conversation_id: "conversation", sha256: digest, size: 3 });
  });

  it("uploads bytes and the same hash only after a lookup miss", async () => {
    const fetch = vi.fn().mockResolvedValueOnce(response({ attachment: null })).mockResolvedValueOnce(response(attachment));
    vi.stubGlobal("fetch", fetch);
    await api.uploadAttachment("other-conversation", new File(["abc"], "notes.md"));
    expect(fetch).toHaveBeenCalledTimes(2);
    const [url, init] = fetch.mock.calls[1];
    expect(url).toBe("/api/v1/attachments");
    expect(init.body.get("sha256")).toBe(digest);
    expect(init.body.get("conversation_id")).toBe("other-conversation");
    expect(await init.body.get("file").text()).toBe("abc");
  });

  it("does not upload after an authorization error", async () => {
    const fetch = vi.fn().mockResolvedValue(new Response(JSON.stringify({ message: "会话不存在" }), { status: 404 }));
    vi.stubGlobal("fetch", fetch);
    await expect(api.uploadAttachment("foreign", new File(["abc"], "notes.md"))).rejects.toThrow("会话不存在");
    expect(fetch).toHaveBeenCalledTimes(1);
  });

  it("reports missing Web Crypto without silently bypassing hashing", async () => {
    vi.stubGlobal("crypto", {});
    const fetch = vi.fn();
    vi.stubGlobal("fetch", fetch);
    await expect(api.uploadAttachment("c", new File(["abc"], "notes.md"))).rejects.toThrow("HTTPS");
    expect(fetch).not.toHaveBeenCalled();
  });
});
