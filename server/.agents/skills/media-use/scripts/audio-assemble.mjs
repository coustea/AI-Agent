#!/usr/bin/env node
// audio-assemble.mjs — mount the engine's audio_meta.json into index.html.
//
// Writes one controlled block between <!-- hf-audio:begin --> and
// <!-- hf-audio:end --> (or replaces the template's <!-- AUDIO_CLIPS -->).
// The block is regenerated on every run, so it is idempotent.
//
// Voice clips start at the scene starts you pass with --starts (comma list,
// seconds). Without --starts the voices are laid out back to back in meta order.

import { existsSync, readFileSync, writeFileSync } from "node:fs";
import { resolve } from "node:path";

const argv = process.argv.slice(2);
const flag = (name, def) => {
  const i = argv.indexOf(`--${name}`);
  return i >= 0 && i + 1 < argv.length ? argv[i + 1] : def;
};
const has = (name) => argv.includes(`--${name}`);
const r3 = (x) => Number(Number(x).toFixed(3));
const esc = (s) => String(s).replace(/&/g, "&amp;").replace(/"/g, "&quot;").replace(/</g, "&lt;");

const metaPath = resolve(flag("meta", "audio_meta.json"));
const compPath = resolve(flag("comp", "index.html"));
const startsArg = flag("starts", null);
const silent = has("silent");
const fixDuration = has("fix-duration");

if (!silent && !existsSync(metaPath)) {
  console.error(`✗ audio_meta.json not found at ${metaPath}`);
  process.exit(1);
}
if (!existsSync(compPath)) {
  console.error(`✗ composition not found at ${compPath}`);
  process.exit(1);
}

let meta = {};
try {
  if (!silent) meta = JSON.parse(readFileSync(metaPath, "utf8"));
} catch (e) {
  console.error(`✗ audio_meta.json parse: ${e.message}`);
  process.exit(1);
}
let comp = readFileSync(compPath, "utf8");

const voices = Array.isArray(meta.voices) ? meta.voices : [];
const sfx = Array.isArray(meta.sfx) ? meta.sfx : [];
const starts = startsArg
  ? startsArg.split(",").map((v) => Number(v.trim())).filter(Number.isFinite)
  : [];

let cursor = 0;
const spans = voices.map((voice, index) => {
  const start = Number.isFinite(starts[index]) ? starts[index] : cursor;
  const duration = Number(voice.duration_s) || 0;
  cursor = start + duration;
  return { id: String(voice.id), start: r3(start), end: r3(start + duration), duration: r3(duration) };
});
const spanById = new Map(spans.map((span) => [span.id, span]));
const maxEnd = spans.reduce((max, span) => Math.max(max, span.end), 0);
const compDurationMatch = /data-duration=["']([\d.]+)["']/.exec(comp);
const compDuration = compDurationMatch ? Number(compDurationMatch[1]) : 0;

const tags = [];
if (!silent) {
  for (const voice of voices) {
    const span = spanById.get(String(voice.id));
    if (!span) continue;
    tags.push(
      `  <audio id="vo-${esc(voice.id)}" class="clip" data-start="${span.start}" ` +
        `data-duration="${span.duration}" data-volume="1" data-audio-group="voiceover" ` +
        `src="${esc(voice.path)}"></audio>`,
    );
  }

  for (const [index, cue] of sfx.entries()) {
    const span = spanById.get(String(cue.id));
    const start = r3((span ? span.start : 0) + (Number(cue.offset_s) || 0));
    tags.push(
      `  <audio id="sfx-${esc(cue.id)}-${index + 1}" class="clip" data-start="${start}" ` +
        `data-duration="${r3(Number(cue.duration_s) || 0)}" ` +
        `data-volume="${r3(Number(cue.volume) || 0.35)}" data-audio-group="sfx" ` +
        `src="${esc(cue.file)}"></audio>`,
    );
  }
}

const block = `<!-- hf-audio:begin -->\n${tags.join("\n")}\n<!-- hf-audio:end -->`;
if (/<!-- hf-audio:begin -->[\s\S]*?<!-- hf-audio:end -->/.test(comp)) {
  comp = comp.replace(/<!-- hf-audio:begin -->[\s\S]*?<!-- hf-audio:end -->/, block);
} else if (comp.includes("<!-- AUDIO_CLIPS -->")) {
  comp = comp.replace("<!-- AUDIO_CLIPS -->", block);
} else {
  comp = comp.replace("</body>", `  ${block}\n</body>`);
}

if (fixDuration && maxEnd > compDuration) {
  comp = comp.replace(
    /(data-composition-id="main"[^>]*data-duration=")([\d.]+)(")/,
    `$1${r3(maxEnd)}$3`,
  );
  console.error(`· root data-duration raised to ${r3(maxEnd)}s`);
}

writeFileSync(compPath, comp);
console.error(
  `✓ audio assemble → ${compPath} (${voices.length} voice, ${sfx.length} sfx)`,
);
