import { strict as assert } from "node:assert";
import { test } from "node:test";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { spawnSync } from "node:child_process";
import { join, dirname } from "node:path";
import { tmpdir } from "node:os";
import { fileURLToPath } from "node:url";

const HERE = dirname(fileURLToPath(import.meta.url));

// The engine is a CLI: it is exercised by spawning it, with Kokoro unavailable
// so no test spends a model load.
function runEngine(request, args = []) {
  const dir = mkdtempSync(join(tmpdir(), "audio-engine-"));
  try {
    writeFileSync(join(dir, "audio_request.json"), JSON.stringify(request));
    return spawnSync(process.execPath, [join(HERE, "audio.mjs"), "--hyperframes", dir, ...args], {
      encoding: "utf8",
      env: { ...process.env, SERVER_PYTHON: "", SKILLS_DIR: "" },
    });
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}

// The engine owns speed parsing; a fallback before the check would turn 0 or junk into 1.
for (const [label, request, args, shown] of [
  ["request speed 5", { speed: 5 }, [], "5"],
  ["request speed 0", { speed: 0 }, [], "0"],
  ["request speed -1", { speed: -1 }, [], "-1"],
  ["request speed text", { speed: "fast" }, [], '"fast"'],
  ["--speed 0", {}, ["--speed", "0"], '"0"'],
  ["--speed text", { speed: 1 }, ["--speed", "abc"], '"abc"'],
]) {
  test(`${label} stops the engine before any TTS runs`, () => {
    const r = runEngine(request, args);
    assert.equal(r.status, 1);
    assert.ok(r.stderr.includes(`speed must be above 0 and at most 3, got ${shown}`), r.stderr);
  });
}

test("a numeric string speed, as the adapters forward it, passes the check", () => {
  const r = runEngine({ speed: "0.8", lines: [{ id: "01", text: "hi" }] });
  assert.doesNotMatch(r.stderr, /speed must/);
});

test("a request without a spoken line stops the engine", () => {
  const r = runEngine({ lines: [{ id: "01", text: "   " }] });
  assert.equal(r.status, 1);
  assert.match(r.stderr, /no narration line with text/);
});

test("a failed narration line stops the engine instead of dropping it", () => {
  const r = runEngine({ lines: [{ id: "01", text: "hi" }] });
  assert.equal(r.status, 1);
  assert.match(r.stderr, /line 01: TTS failed/);
});

test("a language without a default Kokoro voice stops the engine", () => {
  const r = runEngine({ lang: "fr", lines: [{ id: "01", text: "bonjour" }] });
  assert.equal(r.status, 1);
  assert.match(r.stderr, /explicit --voice/);
});

test("a missing audio_request.json stops the engine", () => {
  const dir = mkdtempSync(join(tmpdir(), "audio-engine-missing-"));
  try {
    const r = spawnSync(process.execPath, [join(HERE, "audio.mjs"), "--hyperframes", dir], {
      encoding: "utf8",
    });
    assert.equal(r.status, 1);
    assert.match(r.stderr, /audio_request\.json not found/);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
