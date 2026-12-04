import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { tmpdir } from "node:os";
import { generateStableAudio } from "./bgm.mjs";

function withGenerator(fn) {
  const dir = mkdtempSync(join(tmpdir(), "stable-audio-"));
  const saved = { PATH: process.env.PATH, SERVER_DIR: process.env.SERVER_DIR, HF_HOME: process.env.HF_HOME };
  try {
    const install = join(dir, ".tools/stable-audio-3");
    mkdirSync(install, { recursive: true });
    writeFileSync(join(install, "pyproject.toml"), "");
    process.env.PATH = dir;
    process.env.SERVER_DIR = dir;
    delete process.env.HF_HOME;
    const log = join(dir, "call.json");
    const uv = (body) => writeFileSync(join(dir, "uv"), `#!${process.execPath}\n${body}`, { mode: 0o755 });
    fn({ dir, log, uv });
  } finally {
    for (const [key, value] of Object.entries(saved)) {
      if (value === undefined) delete process.env[key]; else process.env[key] = value;
    }
    rmSync(dir, { recursive: true, force: true });
  }
}

test("Stable Audio forwards the model/device, runs offline, and produces the narration bed", () => {
  withGenerator(({ dir, log, uv }) => {
    uv(`const fs = require("node:fs"); const args = process.argv.slice(2);
      fs.writeFileSync(${JSON.stringify(log)}, JSON.stringify({args, offline: process.env.HF_HUB_OFFLINE, cache: process.env.HF_HOME}));
      fs.writeFileSync(args[args.indexOf("-o") + 1], "generated");`);
    const result = generateStableAudio({ prompt: "calm", durationS: 10, hyperframesDir: dir, model: "small-music", device: "cpu" });
    const call = JSON.parse(readFileSync(log, "utf8"));
    assert.deepEqual(call.args.slice(0, 3), ["run", "--no-sync", "--offline"]);
    assert.equal(call.offline, "1");
    assert.equal(call.cache, join(dir, "models/hf"));
    assert.equal(call.args[call.args.indexOf("--device") + 1], "cpu");
    assert.equal(call.args[call.args.indexOf("--model") + 1], "small-music");
    assert.equal(readFileSync(join(dir, result.path), "utf8"), "generated");
    assert.equal(result.volume, 0.12);
    assert.equal(result.device, "cpu");
  });
});

test("a successful CLI without a fresh output cannot reuse an old BGM", () => {
  withGenerator(({ dir, uv }) => {
    mkdirSync(join(dir, "assets/bgm"), { recursive: true });
    writeFileSync(join(dir, "assets/bgm/track.wav"), "old");
    uv("process.exit(0)");
    assert.throws(() => generateStableAudio({ durationS: 10, hyperframesDir: dir, model: "small-music", device: "cpu" }), /failed/);
  });
});

test("a model failure is propagated without another provider", () => {
  withGenerator(({ dir, uv }) => {
    uv('console.error("model unavailable"); process.exit(2)');
    assert.throws(() => generateStableAudio({ durationS: 10, hyperframesDir: dir, model: "small-music", device: "cpu" }), /model unavailable/);
  });
});
