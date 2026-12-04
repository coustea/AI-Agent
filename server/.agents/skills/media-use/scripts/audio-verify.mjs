#!/usr/bin/env node
// audio-verify.mjs — refuse to publish a video that lacks narration or BGM.
//
// Checks audio_meta, the mounted <audio> ids, the rendered stream, and measured
// loudness. Writes audio_report.json and exits non-zero on any failed check.
//
// Usage:
//   node audio-verify.mjs --meta audio_meta.json --video renders/x.mp4
//        [--comp index.html] [--starts 0,10.8,...] [--report audio_report.json]
//        [--silent]

import { existsSync, readFileSync, writeFileSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { spawnSync } from "node:child_process";

const argv = process.argv.slice(2);
const flag = (name, def) => {
  const i = argv.indexOf(`--${name}`);
  return i >= 0 && i + 1 < argv.length ? argv[i + 1] : def;
};
const has = (name) => argv.includes(`--${name}`);

const metaPath = resolve(flag("meta", "audio_meta.json"));
const video = resolve(flag("video", ""));
const compPath = resolve(flag("comp", "index.html"));
const reportPath = resolve(flag("report", join(dirname(metaPath), "audio_report.json")));
const startsArg = flag("starts", null);
const silent = has("silent");

const checks = [];
const add = (name, ok, detail) => checks.push({ name, ok: Boolean(ok), detail: String(detail ?? "") });

function fail(message) {
  console.error(`✗ ${message}`);
  process.exit(1);
}

if (!existsSync(video)) fail(`video not found: ${video}`);
if (!silent && !existsSync(metaPath)) fail(`audio_meta.json not found: ${metaPath}`);

const meta = silent ? {} : JSON.parse(readFileSync(metaPath, "utf8"));
const voices = Array.isArray(meta.voices) ? meta.voices : [];
const sfx = Array.isArray(meta.sfx) ? meta.sfx : [];
const comp = existsSync(compPath) ? readFileSync(compPath, "utf8") : "";

function probeAudioStreams(file) {
  const r = spawnSync(
    "ffprobe",
    ["-v", "error", "-show_entries", "stream=codec_type", "-of", "csv=p=0", file],
    { encoding: "utf8" },
  );
  if (r.error?.code === "ENOENT") fail("ffprobe is not on PATH");
  return String(r.stdout ?? "")
    .split("\n")
    .map((line) => line.trim())
    .filter(Boolean);
}

function probeDuration(file) {
  const r = spawnSync(
    "ffprobe",
    ["-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", file],
    { encoding: "utf8" },
  );
  return Number(String(r.stdout ?? "").trim()) || 0;
}

function meanVolume(file, start, duration) {
  const args = ["-hide_banner", "-nostats"];
  if (start !== undefined) args.push("-ss", String(start), "-t", String(duration));
  args.push("-i", file, "-af", "volumedetect", "-f", "null", "-");
  const r = spawnSync("ffmpeg", args, { encoding: "utf8" });
  if (r.error?.code === "ENOENT") fail("ffmpeg is not on PATH");
  const match = /mean_volume:\s*(-?[\d.]+) dB/.exec(r.stderr ?? "");
  return match ? Number(match[1]) : NaN;
}

const streams = probeAudioStreams(video);
add("audio stream policy", silent ? !streams.includes("audio") : streams.includes("audio"), streams.join(",") || "none");

if (!silent) {
  add("narration present", voices.length > 0, `${voices.length} voice line(s)`);
  add("BGM present", Boolean(meta.bgm), meta.bgm?.path ?? "missing");
  add("BGM in composition", comp.includes('id="bgm"'), meta.bgm?.path ?? "missing");
  for (const voice of voices) {
    add(`voice ${voice.id} mounted`, comp.includes(`id="vo-${voice.id}"`), voice.path ?? "");
  }
  for (const [index, cue] of sfx.entries()) {
    add(`sfx ${cue.id} mounted`, comp.includes(`id="sfx-${cue.id}-${index + 1}"`), cue.file ?? "");
  }

  const whole = meanVolume(video);
  add("audio not silent", isFinite(whole) && whole > -45, `${whole.toFixed(1)} dB`);

  const durations = voices.map((v) => Number(v.duration_s) || 0);
  const starts = startsArg
    ? startsArg.split(",").map((v) => Number(v.trim())).filter(Number.isFinite)
    : [];
  let cursor = 0;
  const spans = voices.map((voice, index) => {
    const start = Number.isFinite(starts[index]) ? starts[index] : cursor;
    cursor = start + durations[index];
    return { start, end: cursor, duration: durations[index] };
  });
  const maxEnd = spans.reduce((max, span) => Math.max(max, span.end), 0);
  const total = probeDuration(video) || Math.max(maxEnd, 1);
  const first = spans[0];
  const bgmStart = maxEnd + 0.2;
  const bgmWindow = Math.max(0, Math.min(5, total - bgmStart));
  if (first && bgmWindow > 1) {
    const voiceMean = meanVolume(video, first.start, Math.max(0.5, first.duration));
    const bgmMean = meanVolume(video, bgmStart, bgmWindow);
    add(
      "voice over BGM",
      isFinite(voiceMean) && isFinite(bgmMean) && voiceMean >= bgmMean + 6,
      `voice ${isFinite(voiceMean) ? voiceMean.toFixed(1) : "?"} dB, bgm-only ` +
        `${isFinite(bgmMean) ? bgmMean.toFixed(1) : "?"} dB`,
    );
  }
}

const ok = checks.every((check) => check.ok);
const report = { ok, video, meta: metaPath, checks };
writeFileSync(reportPath, `${JSON.stringify(report, null, 2)}\n`);

for (const check of checks) {
  console.error(`${check.ok ? "✓" : "✗"} ${check.name}: ${check.detail}`);
}
console.error(`audio report → ${reportPath}`);
process.exit(ok ? 0 : 1);
