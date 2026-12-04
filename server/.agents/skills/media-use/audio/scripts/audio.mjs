#!/usr/bin/env node
// audio.mjs — the project's audio engine: Kokoro narration + Stable Audio 3 BGM
// + bundled SFX, written to audio_meta.json for audio-assemble.mjs to mount.
//
//   node <MEDIA_DIR>/audio/scripts/audio.mjs --hyperframes . --request ./audio_request.json --out ./audio_meta.json
//
// Project rules:
//   TTS : Kokoro only, through the bundled kokoro-tts skill (`kokoro_tts.py`).
//   BGM : Stable Audio 3 only. No HeyGen / Lyria / MusicGen / bundled fallback.
//   SFX : bundled 19-file library (offline; no network).
// A failed narration line or a failed BGM generation stops the run: a video is
// never delivered without both.
//
// ── audio_request.json (input) ────────────────────────────────────────────────
//   {
//     "lang": "zh", "speed": 1.0, "voice": null,
//     "lines": [ { "id": "01", "text": "...", "sfx": ["whoosh"] } ],
//     "bgm": { "duration_s": 60, "prompt": "calm cinematic underscore",
//              "model": "auto", "device": "auto" }
//   }
//
// ── audio_meta.json (output, id-keyed) ───────────────────────────────────────
//   { voice_id, bgm: { path, volume, duration_s, model, device },
//     voices: [ { id, path, duration_s, words: [{id,text,start,end}] } ],
//     sfx:    [ { id, name, file, source, offset_s, duration_s, volume } ],
//     total_duration_s }

import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { ffprobeDuration, resolveVoiceId, synthesizeOne, withWordIds } from "./lib/tts.mjs";
import { generateStableAudio } from "./lib/bgm.mjs";
import { resolveSfx } from "./lib/sfx.mjs";
import { mapWithConcurrency } from "./lib/concurrency.mjs";

const argv = process.argv.slice(2);
const flag = (name, def) => {
  const i = argv.indexOf(`--${name}`);
  return i >= 0 && i + 1 < argv.length ? argv[i + 1] : def;
};
const die = (m) => {
  console.error(`✗ audio engine: ${m}`);
  process.exit(1);
};
const r3 = (x) => Number(x.toFixed(3));

// Kokoro loads its own model per subprocess; cap the number of concurrent lines
// so a cold start does not multiply the memory cost by the line count.
const ttsConcurrency = Math.max(1, Number(process.env.HYPERFRAMES_TTS_CONCURRENCY) || 4);

const hyperframesDir = resolve(flag("hyperframes", "."));
const requestPath = resolve(flag("request", join(hyperframesDir, "audio_request.json")));
const outPath = resolve(flag("out", join(hyperframesDir, "audio_meta.json")));

if (!existsSync(requestPath)) die(`audio_request.json not found at ${requestPath}`);
let request;
try {
  request = JSON.parse(readFileSync(requestPath, "utf8"));
} catch (e) {
  die(`audio_request.json parse: ${e.message}`);
}
const lines = Array.isArray(request.lines) ? request.lines : [];
const ids = lines.map((line) => String(line.id ?? ""));
if (ids.some((id) => !/^[a-zA-Z0-9_-]+$/.test(id)) || new Set(ids).size !== ids.length)
  die("lines[].id must be unique and contain only letters, digits, underscores or hyphens");
const lang = flag("lang", null) || request.lang || "zh";
const speedInput = flag("speed", null) ?? request.speed ?? 1;
const speed = Number(speedInput);
if (!(speed > 0 && speed <= 3))
  die(`speed must be above 0 and at most 3, got ${JSON.stringify(speedInput)}`);

const anomalies = [];

/** Read the root composition's data-duration, falling back to the first one. */
function readRootDuration(dir) {
  try {
    const html = readFileSync(join(dir, "index.html"), "utf8");
    const main = /data-composition-id=["']main["'][^>]*?data-duration=["']([\d.]+)["']/.exec(html);
    if (main) return Number(main[1]);
    const any = /data-duration=["']([\d.]+)["']/.exec(html);
    return any ? Number(any[1]) : 0;
  } catch {
    return 0;
  }
}

// ── TTS ───────────────────────────────────────────────────────────────────────
const spoken = lines.filter((line) => String(line.text ?? "").trim());
if (!spoken.length) die("audio_request.json has no narration line with text");
let voiceId;
try {
  voiceId = resolveVoiceId({ userVoice: flag("voice", null) || request.voice, lang });
} catch (e) {
  die(e.message);
}
console.error(`· tts: kokoro · voice ${voiceId} · ${spoken.length} line(s)`);

const synthLine = async (line) => {
  const id = String(line.id);
  const rel = `assets/voice/${id}.wav`;
  const abs = join(hyperframesDir, rel);
  const { ok, words, error } = await synthesizeOne({
    text: String(line.text).trim(),
    voiceId,
    speed,
    wavAbs: abs,
    hyperframesDir,
  });
  if (!ok) die(`line ${id}: TTS failed — ${error}`);
  const duration = ffprobeDuration(abs);
  if (!isFinite(duration) || duration <= 0) die(`line ${id}: bad voice duration at ${rel}`);
  return { id, path: rel, duration_s: r3(duration), words: withWordIds(words) };
};
const voices = await mapWithConcurrency(spoken, ttsConcurrency, synthLine);
for (const voice of voices)
  console.error(`  voice ${voice.id}: ${voice.path} (${voice.duration_s}s, ${voice.words.length} words)`);
const totalDuration = r3(voices.reduce((a, v) => a + (v.duration_s || 0), 0));

// ── BGM ─────────────────────────────────────────────────────────────────────
const prompt = request.bgm?.prompt || "calm cinematic tech underscore";
const targetSeconds =
  Number(request.bgm?.duration_s) || readRootDuration(hyperframesDir) || totalDuration || 30;
let bgm;
try {
  const generated = generateStableAudio({
    prompt,
    durationS: targetSeconds,
    hyperframesDir,
    model: flag("bgm-model", request.bgm?.model || "auto"),
    device: flag("device", request.bgm?.device || "auto"),
  });
  bgm = {
    path: generated.path,
    volume: generated.volume,
    duration_s: generated.duration_s,
    model: generated.model,
    device: generated.device,
  };
  console.error(`  bgm: ${bgm.path} (Stable Audio ${bgm.model}, ${bgm.device})`);
} catch (e) {
  die(`bgm generation failed: ${e.message}`);
}

// ── SFX ─────────────────────────────────────────────────────────────────────
const cues = lines.flatMap((line) =>
  (Array.isArray(line.sfx) ? line.sfx : [])
    .map((name) => ({ id: String(line.id), name: String(name).trim() }))
    .filter((cue) => cue.name),
);
const resolved = resolveSfx({ cues, hyperframesDir });
anomalies.push(...resolved.anomalies);
console.error(`· sfx: ${resolved.sfx.length} cue(s) resolved from the bundled library`);

// ── write audio_meta.json ─────────────────────────────────────────────────────
const meta = { voice_id: voiceId, bgm, voices, sfx: resolved.sfx, total_duration_s: totalDuration };
mkdirSync(dirname(outPath), { recursive: true });
writeFileSync(outPath, `${JSON.stringify(meta, null, 2)}\n`);

console.log(`✓ audio engine → ${outPath}`);
console.log(`  voices: ${voices.length}  ·  bgm: ${bgm.model} (${bgm.device})  ·  sfx: ${resolved.sfx.length}`);
console.log(`  total voice duration: ${totalDuration}s`);
if (anomalies.length) {
  console.log(`\nanomalies (non-fatal):`);
  for (const anomaly of anomalies) console.log(`  - ${anomaly}`);
}
