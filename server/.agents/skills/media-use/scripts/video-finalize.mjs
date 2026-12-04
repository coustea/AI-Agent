#!/usr/bin/env node
// video-finalize.mjs — the single command that turns a HyperFrames project into
// a delivered video with narration + BGM + SFX.
//
//   audio-pipeline → hyperframes check → hyperframes render → audio-verify → output/
//
// Stops on the first failure; the rendered file is never copied when verification
// fails. `--silent` is the only way to skip audio, and it must be explicit.
//
// Usage:
//   node video-finalize.mjs --project <dir> [--name video.mp4] [--output <dir>]
//        [--request audio_request.json] [--meta audio_meta.json]
//        [--starts 0,10.8,...]
//        [--model auto|small-music|medium] [--device auto|cpu|mps|cuda] [--silent]

import { copyFileSync, existsSync, mkdirSync, rmSync } from "node:fs";
import { basename, dirname, isAbsolute, join, relative, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { spawnSync } from "node:child_process";

const HERE = dirname(fileURLToPath(import.meta.url));
const argv = process.argv.slice(2);
const flag = (name, def) => {
  const i = argv.indexOf(`--${name}`);
  return i >= 0 && i + 1 < argv.length ? argv[i + 1] : def;
};
const has = (name) => argv.includes(`--${name}`);

const projectArg = flag("project", null);
const project = projectArg ? resolve(projectArg) : null;
if (!project || !existsSync(join(project, "index.html"))) {
  console.error("✗ --project <dir> is required");
  process.exit(1);
}
const request = resolve(project, flag("request", "audio_request.json"));
const meta = resolve(project, flag("meta", "audio_meta.json"));
const comp = join(project, "index.html");
const starts = flag("starts", null);
const model = flag("model", null);
const device = flag("device", null);
const silent = has("silent");
const name = flag("name", "video.mp4");
if (name !== basename(name) || !name.endsWith(".mp4")) {
  console.error("✗ --name must be a file name ending in .mp4");
  process.exit(1);
}
function deriveDefaultOutputDir(projectDir) {
  if (process.env.WORKSPACE) {
    return join(process.env.WORKSPACE, "output");
  }
  let cur = projectDir;
  while (true) {
    const parent = dirname(cur);
    if (basename(cur) === ".temp" && parent !== cur) {
      return join(parent, "output");
    }
    if (parent === cur) {
      break;
    }
    cur = parent;
  }
  return join(projectDir, "output");
}

function isSameOrInside(target, parent) {
  const rel = relative(parent, target);
  return rel === "" || (!rel.startsWith("..") && !isAbsolute(rel));
}

const outputDir = resolve(flag("output", deriveDefaultOutputDir(project)));
if (
  isSameOrInside(project, outputDir)
  || basename(project) === "output"
  || basename(dirname(project)) === "output"
) {
  console.error(
    `✗ --project (${project}) must not be inside or equal to output directory (${outputDir}); place video sources under .temp/video/<slug>`,
  );
  process.exit(1);
}

function run(command, args, label, cwd = project) {
  console.error(`· ${label}`);
  const r = spawnSync(command, args, { cwd, stdio: "inherit" });
  if (r.status !== 0) {
    console.error(`✗ ${label} failed (status ${r.status})`);
    process.exit(r.status ?? 1);
  }
}

const node = process.execPath;
const pipeline = join(HERE, "audio-pipeline.mjs");
const verify = join(HERE, "audio-verify.mjs");

run(
  node,
  [
    pipeline,
    "--project",
    project,
    "--request",
    request,
    "--meta",
    meta,
    "--comp",
    comp,
    ...(model ? ["--model", model] : []),
    ...(device ? ["--device", device] : []),
    ...(starts ? ["--starts", starts] : []),
    ...(silent ? ["--silent"] : []),
  ],
  "audio pipeline",
);

const npx = process.platform === "win32" ? "npx.cmd" : "npx";
run(npx, ["--no-install", "hyperframes", "check", "--json"], "hyperframes check");
const rendersDir = join(project, "renders");
mkdirSync(rendersDir, { recursive: true });
const video = join(rendersDir, name);
rmSync(video, { force: true });
run(npx, ["--no-install", "hyperframes", "render", "--output", video], "hyperframes render");
if (silent && existsSync(video)) {
  const muted = join(rendersDir, `.silent-${name}`);
  run("ffmpeg", ["-y", "-v", "error", "-i", video, "-map", "0:v:0", "-c:v", "copy", "-an", muted], "remove audio (explicit --silent)");
  copyFileSync(muted, video);
  rmSync(muted);
}
if (!existsSync(video)) {
  console.error(`✗ render did not produce ${video}`);
  process.exit(1);
}

run(
  node,
  [
    verify,
    "--meta",
    meta,
    "--video",
    video,
    "--comp",
    comp,
    ...(starts ? ["--starts", starts] : []),
    ...(silent ? ["--silent"] : []),
  ],
  "audio verify",
);

mkdirSync(outputDir, { recursive: true });
const delivered = join(outputDir, name);
copyFileSync(video, delivered);
console.error(`✓ delivered → ${delivered}`);
