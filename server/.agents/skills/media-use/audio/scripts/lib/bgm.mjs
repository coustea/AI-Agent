// bgm.mjs — the single BGM generator for the media audio engine.
//
// Project rule: background music comes from Stable Audio 3 only. There is no
// HeyGen / Lyria / MusicGen / bundled-track fallback: if the model or the CLI is
// missing, generation fails loudly so a video is never delivered without BGM.
//
// Stable Audio 3 is installed as an isolated uv project (default
// `server/.tools/stable-audio-3`) so its torch 2.7 stack never collides with the
// backend venv. Model weights are downloaded before the app runs (see README);
// this module never triggers a network download itself.

import { spawnSync } from "node:child_process";
import { existsSync, mkdirSync, renameSync, rmSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const HERE = dirname(fileURLToPath(import.meta.url));
const r3 = (x) => Number(x.toFixed(3));

/** Server root: SERVER_DIR from the shell, else six levels above this file. */
function serverDir() {
  const envDir = process.env.SERVER_DIR;
  if (envDir) return resolve(envDir);
  return resolve(HERE, "..", "..", "..", "..", "..", "..");
}

/** Locate the isolated Stable Audio 3 checkout, or null when it is not installed. */
export function resolveStableAudioProject() {
  const project = join(serverDir(), ".tools", "stable-audio-3");
  return existsSync(join(project, "pyproject.toml")) ? project : null;
}

/** Max generation length per Stable Audio 3 model (seconds). */
function maxSeconds(model) {
  return model === "medium" ? 380 : 120;
}

/**
 * Pick small-music or medium from the machine's capabilities.
 * CUDA with >=12 GiB VRAM gets medium; everything else gets small-music.
 */
export function detectStableAudioModel() {
  if (process.platform === "darwin" && process.arch === "arm64") return "small-music";
  const r = spawnSync(
    "nvidia-smi",
    ["--query-gpu=memory.total", "--format=csv,noheader,nounits"],
    { encoding: "utf8" },
  );
  if (r.status === 0) {
    const mb = Math.max(
      0,
      ...String(r.stdout)
        .split(/\s+/)
        .map((v) => Number(v))
        .filter(Number.isFinite),
    );
    if (mb >= 12000) return "medium";
  }
  return "small-music";
}

/** Human-readable device label for audio_meta / logs. */
function deviceLabel(model) {
  if (model === "medium") return "cuda";
  if (process.platform === "darwin" && process.arch === "arm64") return "mps";
  return "cpu";
}

/** Last few lines of a command's output, for an actionable error. */
function tail(text, lines = 6) {
  return String(text ?? "")
    .trim()
    .split("\n")
    .slice(-lines)
    .join(" ");
}

/**
 * Generate a BGM bed with Stable Audio 3 and write it under assets/bgm/.
 *
 * Throws when the project/model is missing, generation fails, or ffmpeg cannot
 * extend a short clip to the requested duration. Callers must fail the video
 * instead of continuing without music.
 *
 * Args:
 *   prompt: Mood prompt for the model.
 *   durationS: Target length in seconds (the whole composition).
 *   hyperframesDir: Project root that owns assets/bgm/.
 *   model: "auto" | "small-music" | "medium".
 *   device: "auto" | "cpu" | "mps" | "cuda" (recorded in metadata).
 * Returns:
 *   { path, volume, duration_s, model, device, provider }
 */
export function generateStableAudio({
  prompt,
  durationS,
  hyperframesDir,
  model = "auto",
  device = "auto",
}) {
  const project = resolveStableAudioProject();
  if (!project) {
    throw new Error(
      "Stable Audio 3 is not installed. README: clone Stability-AI/stable-audio-3 into " +
        "server/.tools/stable-audio-3 and run `uv sync`.",
    );
  }
  const chosen = model === "auto" ? detectStableAudioModel() : String(model);
  if (!["small-music", "medium"].includes(chosen)) {
    throw new Error(`unsupported Stable Audio model "${chosen}" (small-music | medium)`);
  }
  const target = Math.max(1, Number(durationS) || 30);
  const generateS = Math.min(target, maxSeconds(chosen));
  const rel = "assets/bgm/track.wav";
  const abs = join(hyperframesDir, rel);
  mkdirSync(dirname(abs), { recursive: true });

  const hfHome = process.env.HF_HOME || join(serverDir(), "models", "hf");
  rmSync(abs, { force: true });
  const args = [
    "run",
    "--no-sync",
    "--offline",
    "--project",
    project,
    "stable-audio",
    "--model",
    chosen,
    "-p",
    String(prompt || "calm cinematic tech underscore"),
    "--duration",
    String(generateS),
    "-o",
    abs,
  ];
  if (!["auto", "cpu", "mps", "cuda"].includes(device)) {
    throw new Error(`unsupported Stable Audio device "${device}"`);
  }
  const chosenDevice = device === "auto" ? deviceLabel(chosen) : device;
  args.push("--device", chosenDevice);
  const timeout = Number(process.env.MEDIA_STABLE_AUDIO_TIMEOUT_MS) || 30 * 60 * 1000;
  const r = spawnSync("uv", args, {
    cwd: hyperframesDir,
    env: { ...process.env, HF_HOME: hfHome, HF_HUB_OFFLINE: "1" },
    encoding: "utf8",
    timeout,
    maxBuffer: 32 * 1024 * 1024,
  });
  if (r.error?.code === "ENOENT") {
    throw new Error("`uv` is not on PATH; install uv before running the media pipeline.");
  }
  if (r.error?.code === "ETIMEDOUT" || r.signal) {
    throw new Error(`Stable Audio generation timed out after ${Math.round(timeout / 1000)}s.`);
  }
  if (r.status !== 0 || !existsSync(abs)) {
    throw new Error(
      `Stable Audio (${chosen}) failed (status ${r.status}): ${tail(r.stderr || r.stdout)}. ` +
        "README: download stabilityai/stable-audio-3-small-music (or -medium) into " +
        `${hfHome} and accept the Stability AI Community License.`,
    );
  }

  if (generateS < target) {
    const tmp = `${abs}.loop.wav`;
    const fadeOut = Math.max(0, target - 0.8).toFixed(3);
    const loop = spawnSync(
      "ffmpeg",
      [
        "-y",
        "-loglevel",
        "error",
        "-stream_loop",
        "-1",
        "-i",
        abs,
        "-t",
        String(target),
        "-af",
        `afade=t=in:st=0:d=0.3,afade=t=out:st=${fadeOut}:d=0.8`,
        tmp,
      ],
      { encoding: "utf8" },
    );
    if (loop.status !== 0 || !existsSync(tmp)) {
      throw new Error(`ffmpeg could not loop the BGM to ${target}s: ${tail(loop.stderr)}`);
    }
    rmSync(abs, { force: true });
    renameSync(tmp, abs);
  }

  return {
    path: rel,
    volume: 0.12,
    duration_s: r3(target),
    model: chosen,
    device: chosenDevice,
    provider: "stableaudio",
  };
}
