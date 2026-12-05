#!/usr/bin/env node
// audio-pipeline.mjs — the deterministic audio step for a HyperFrames project.
//
//   1. audio.mjs: Kokoro TTS + bundled SFX → audio_meta.json
//   2. audio-assemble.mjs: mount the <audio> elements into index.html
//
// Any TTS failure stops here (non-zero). There is no silent fallback and no
// "render anyway" path; callers must fix the model/tool and rerun.
//
// Usage:
//   node audio-pipeline.mjs --project <dir> [--request audio_request.json]
//        [--meta audio_meta.json] [--comp index.html] [--starts 0,10.8,...]
//        [--silent]

import { spawnSync } from "node:child_process";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const HERE = dirname(fileURLToPath(import.meta.url));
const argv = process.argv.slice(2);
const flag = (name, def) => {
  const i = argv.indexOf(`--${name}`);
  return i >= 0 && i + 1 < argv.length ? argv[i + 1] : def;
};
const has = (name) => argv.includes(`--${name}`);

const project = resolve(flag("project", "."));
const request = resolve(project, flag("request", "audio_request.json"));
const meta = resolve(project, flag("meta", "audio_meta.json"));
const comp = resolve(project, flag("comp", "index.html"));
const starts = flag("starts", null);
const silent = has("silent");

function run(script, args, label) {
  console.error(`· ${label}`);
  const r = spawnSync(process.execPath, [script, ...args], { stdio: "inherit" });
  if (r.status !== 0) {
    console.error(`✗ ${label} failed (status ${r.status})`);
    process.exit(r.status ?? 1);
  }
}

const audioScript = join(HERE, "..", "audio", "scripts", "audio.mjs");
const assembleScript = join(HERE, "audio-assemble.mjs");

if (!silent) {
  run(
    audioScript,
    [
      "--hyperframes",
      project,
      "--request",
      request,
      "--out",
      meta,
    ],
    "audio engine (Kokoro TTS + SFX)",
  );
}

const assembleArgs = ["--meta", meta, "--comp", comp];
if (starts) assembleArgs.push("--starts", starts);
if (silent) assembleArgs.push("--silent");
run(assembleScript, assembleArgs, "audio assemble (mount <audio> into index.html)");

console.error(silent ? "✓ audio pipeline skipped (explicit --silent)" : "✓ audio pipeline complete");
