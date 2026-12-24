// tts.mjs — the project's single TTS implementation: the local Kokoro model run
// through the bundled kokoro-tts skill. There is no HeyGen / ElevenLabs / Gemini
// path and no `npx hyperframes tts`: narration always comes from kokoro_tts.py.

import { spawn, spawnSync } from "node:child_process";
import { existsSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const HERE = dirname(fileURLToPath(import.meta.url));

/** Derive bundled Kokoro Python and skills directory unless explicitly set in env. */
export function resolveKokoroRuntime() {
  const skillsDir = process.env.SKILLS_DIR ?? resolve(HERE, "..", "..", "..", "..");
  const serverDir = resolve(HERE, "..", "..", "..", "..", "..", "..");
  const defaultPython =
    process.platform === "win32"
      ? join(serverDir, "myvenv", "Scripts", "python.exe")
      : join(serverDir, "myvenv", "bin", "python");
  const serverPython = process.env.SERVER_PYTHON ?? defaultPython;
  return { serverPython, skillsDir };
}

/** Default Kokoro voice per language; any other language needs an explicit voice. */
export function resolveVoiceId({ userVoice, lang = "en" } = {}) {
  if (userVoice) return userVoice;
  if (String(lang).toLowerCase().startsWith("zh")) return "zf_001";
  if (lang === "en") return "am_michael";
  throw new Error(`Kokoro needs an explicit --voice for lang "${lang}" (see references/tts.md)`);
}

export function withWordIds(words) {
  return (words ?? []).map((w, i) => ({
    id: `w${i}`,
    text: w.text,
    start: w.start,
    end: w.end,
  }));
}

/** `ffmpeg -i <file>` prints a `Duration:` line to stderr even when it exits non-zero. */
export function parseFfmpegDurationBanner(stderrText) {
  const match = /Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)/.exec(stderrText ?? "");
  if (!match) return NaN;
  const [, hours, minutes, seconds] = match;
  return Number(hours) * 3600 + Number(minutes) * 60 + Number(seconds);
}

/** Some ffmpeg distributions ship ffmpeg without ffprobe; measure with ffmpeg then. */
function ffmpegDurationFallback(absPath) {
  const r = spawnSync("ffmpeg", ["-i", absPath], { encoding: "utf8" });
  return parseFfmpegDurationBanner(r.stderr);
}

export function ffprobeDuration(absPath) {
  const r = spawnSync(
    "ffprobe",
    ["-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", "--", absPath],
    { encoding: "utf8" },
  );
  if (r.error?.code === "ENOENT") return ffmpegDurationFallback(absPath);
  if (r.status !== 0) return NaN;
  return parseFloat(String(r.stdout).trim());
}

function relTo(base, abs) {
  return abs.startsWith(base + "/") ? abs.slice(base.length + 1) : abs;
}

/**
 * Synthesize one narration line into wavAbs with kokoro_tts.py.
 *
 * Returns { ok, words, error } and never throws: `words` carries the sentence
 * timings kokoro_tts.py prints as JSON, or null when it printed none.
 */
export async function synthesizeOne({ text, voiceId, speed = 1, wavAbs, hyperframesDir }) {
  const { serverPython, skillsDir } = resolveKokoroRuntime();
  if (!serverPython || !skillsDir) {
    return {
      ok: false,
      words: null,
      error: "SERVER_PYTHON / SKILLS_DIR are empty; cannot run kokoro_tts.py",
    };
  }
  const script = join(skillsDir, "kokoro-tts", "scripts", "kokoro_tts.py");
  if (!existsSync(script)) {
    return { ok: false, words: null, error: `kokoro_tts.py not found at ${script}` };
  }
  const args = [
    script,
    "--text",
    text,
    "--output",
    relTo(hyperframesDir, wavAbs),
    "--voice",
    voiceId,
    "--speed",
    String(speed),
    "--device",
    "auto",
  ];
  const r = await new Promise((resolve) => {
    const p = spawn(serverPython, args, {
      cwd: hyperframesDir,
      stdio: ["ignore", "pipe", "pipe"],
    });
    let stdout = "";
    let stderr = "";
    p.stdout?.on("data", (chunk) => (stdout += chunk));
    p.stderr?.on("data", (chunk) => (stderr += chunk));
    p.on("exit", (code) => resolve({ status: code ?? -1, stdout, stderr }));
    p.on("error", (error) => resolve({ status: -1, stdout, stderr: stderr || String(error) }));
  });
  if (r.status !== 0 || !existsSync(wavAbs)) {
    const why = String(r.stderr || r.stdout || "")
      .trim()
      .split("\n")
      .slice(-3)
      .join(" ");
    return {
      ok: false,
      words: null,
      error: `kokoro_tts.py failed (${r.status})${why ? `: ${why}` : ""}`,
    };
  }
  let words = null;
  const jsonLine = String(r.stdout || "")
    .trim()
    .split("\n")
    .reverse()
    .find((line) => line.trim().startsWith("{"));
  if (jsonLine) {
    try {
      const meta = JSON.parse(jsonLine);
      if (Array.isArray(meta.segments)) {
        words = meta.segments.map((segment) => {
          const start = Number(segment.start) || 0;
          return {
            text: String(segment.text ?? ""),
            start,
            end: start + (Number(segment.duration) || 0),
          };
        });
      }
    } catch {
      // Losing sentence timings costs caption precision, not the narration itself.
    }
  }
  return { ok: true, words };
}
