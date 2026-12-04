import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, readFileSync, writeFileSync, chmodSync, rmSync } from "node:fs";
import { join, dirname } from "node:path";
import { tmpdir } from "node:os";
import {
  parseFfmpegDurationBanner,
  ffprobeDuration,
  resolveVoiceId,
  resolveKokoroRuntime,
  synthesizeOne,
} from "./tts.mjs";

test("parseFfmpegDurationBanner reads ffmpeg's stderr Duration line", () => {
  const stderr = [
    "ffmpeg version 6.0",
    "Input #0, wav, from 'a.wav':",
    "  Duration: 00:00:03.42, bitrate: 705 kb/s",
    "At least one output file must be specified",
  ].join("\n");
  assert.equal(parseFfmpegDurationBanner(stderr), 3.42);
});

test("parseFfmpegDurationBanner handles an hours component", () => {
  const stderr = "  Duration: 01:02:03.50, start: 0.000000, bitrate: 128 kb/s";
  assert.equal(parseFfmpegDurationBanner(stderr), 3723.5);
});

test("parseFfmpegDurationBanner returns NaN when there is no Duration line", () => {
  assert.ok(Number.isNaN(parseFfmpegDurationBanner("ffmpeg: command not found")));
  assert.ok(Number.isNaN(parseFfmpegDurationBanner("")));
  assert.ok(Number.isNaN(parseFfmpegDurationBanner(undefined)));
});

test("ffprobeDuration falls back to ffmpeg when the ffprobe binary itself is missing", () => {
  const dir = mkdtempSync(join(tmpdir(), "tts-ffprobe-fallback-"));
  const fakeFfmpeg = join(dir, "ffmpeg");
  writeFileSync(
    fakeFfmpeg,
    "#!/bin/sh\necho 'Duration: 00:00:02.50, start: 0.000000, bitrate: 128 kb/s' 1>&2\nexit 1\n",
  );
  chmodSync(fakeFfmpeg, 0o755);
  const originalPath = process.env.PATH;
  try {
    process.env.PATH = dir; // only the fake ffmpeg resolves; no real ffprobe on this PATH
    assert.equal(ffprobeDuration("/does/not/matter.wav"), 2.5);
  } finally {
    process.env.PATH = originalPath;
    rmSync(dir, { recursive: true, force: true });
  }
});

test("ffprobeDuration returns NaN when neither ffprobe nor ffmpeg resolve", () => {
  const dir = mkdtempSync(join(tmpdir(), "tts-no-binaries-"));
  const originalPath = process.env.PATH;
  try {
    process.env.PATH = dir;
    assert.ok(Number.isNaN(ffprobeDuration("/does/not/matter.wav")));
  } finally {
    process.env.PATH = originalPath;
    rmSync(dir, { recursive: true, force: true });
  }
});

test("resolveVoiceId defaults per language and honours an explicit voice", () => {
  assert.equal(resolveVoiceId({ lang: "zh" }), "zf_001");
  assert.equal(resolveVoiceId({ lang: "zh-CN" }), "zf_001");
  assert.equal(resolveVoiceId({ lang: "en" }), "am_michael");
  assert.equal(resolveVoiceId({ lang: "en", userVoice: "voice_custom" }), "voice_custom");
  assert.throws(() => resolveVoiceId({ lang: "fr" }), /explicit --voice/);
});

// A fake interpreter records the argv and creates the requested WAV, so a dropped
// flag fails here.
async function kokoroRun(options = {}, script = "") {
  const dir = mkdtempSync(join(tmpdir(), "tts-kokoro-"));
  const argvLog = join(dir, "argv.txt");
  const skills = join(dir, "skills");
  mkdirSync(join(skills, "kokoro-tts", "scripts"), { recursive: true });
  writeFileSync(join(skills, "kokoro-tts", "scripts", "kokoro_tts.py"), "#!/bin/sh\nexit 0\n", {
    mode: 0o755,
  });
  writeFileSync(
    join(dir, "python"),
    `#!/bin/sh\nprintf '%s\\n' "$@" > "${argvLog}"\nout=""\nwhile [ $# -gt 0 ]; do if [ "$1" = "--output" ]; then out="$2"; shift; fi; shift; done\n[ -n "$out" ] && mkdir -p "$(dirname "$out")" && : > "$out"\n${script}\n`,
    { mode: 0o755 },
  );
  const saved = {
    SERVER_PYTHON: process.env.SERVER_PYTHON,
    SKILLS_DIR: process.env.SKILLS_DIR,
  };
  try {
    process.env.SERVER_PYTHON = join(dir, "python");
    process.env.SKILLS_DIR = skills;
    const result = await synthesizeOne({
      text: "hi",
      voiceId: "am_michael",
      wavAbs: join(dir, "assets", "voice", "line-0.wav"),
      hyperframesDir: dir,
      ...options,
    });
    return { result, argv: readFileSync(argvLog, "utf8").trim().split("\n"), dir };
  } finally {
    for (const [key, value] of Object.entries(saved)) {
      if (value === undefined) delete process.env[key];
      else process.env[key] = value;
    }
  }
}

test(
  "synthesizeOne forwards the script, text, voice, speed and device to kokoro_tts.py",
  { skip: process.platform === "win32" },
  async () => {
    const { result, argv, dir } = await kokoroRun({ speed: 0.8 });
    try {
      assert.deepEqual(result, { ok: true, words: null });
      assert.match(argv[0], /kokoro_tts\.py$/);
      assert.deepEqual(argv.slice(1), [
        "--text",
        "hi",
        "--output",
        "assets/voice/line-0.wav",
        "--voice",
        "am_michael",
        "--speed",
        "0.8",
        "--device",
        "auto",
      ]);
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  },
);

test(
  "synthesizeOne always passes the default speed explicitly",
  { skip: process.platform === "win32" },
  async () => {
    const { argv, dir } = await kokoroRun();
    try {
      assert.deepEqual(argv.slice(-4), ["--speed", "1", "--device", "auto"]);
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  },
);

test(
  "synthesizeOne turns the printed segments into word timings",
  { skip: process.platform === "win32" },
  async () => {
    const { result, dir } = await kokoroRun(
      {},
      `printf '%s\\n' '{"segments":[{"text":"你好。","start":0,"duration":0.6},{"text":"世界。","start":0.8,"duration":0.5}]}'`,
    );
    try {
      assert.equal(result.ok, true);
      assert.deepEqual(result.words, [
        { text: "你好。", start: 0, end: 0.6 },
        { text: "世界。", start: 0.8, end: 1.3 },
      ]);
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  },
);

test("synthesizeOne reports a non-zero exit with the tail of the output", async () => {
  const dir = mkdtempSync(join(tmpdir(), "tts-kokoro-fail-"));
  const skills = join(dir, "skills");
  mkdirSync(join(skills, "kokoro-tts", "scripts"), { recursive: true });
  writeFileSync(join(skills, "kokoro-tts", "scripts", "kokoro_tts.py"), "#!/bin/sh\nexit 0\n");
  writeFileSync(join(dir, "python"), "#!/bin/sh\necho 'KokoroError: model missing' 1>&2\nexit 3\n", {
    mode: 0o755,
  });
  const saved = { SERVER_PYTHON: process.env.SERVER_PYTHON, SKILLS_DIR: process.env.SKILLS_DIR };
  try {
    process.env.SERVER_PYTHON = join(dir, "python");
    process.env.SKILLS_DIR = skills;
    const result = await synthesizeOne({
      text: "hi",
      voiceId: "zf_001",
      wavAbs: join(dir, "line.wav"),
      hyperframesDir: dir,
    });
    assert.equal(result.ok, false);
    assert.match(result.error, /kokoro_tts\.py failed \(3\)/);
    assert.match(result.error, /model missing/);
  } finally {
    for (const [key, value] of Object.entries(saved)) {
      if (value === undefined) delete process.env[key];
      else process.env[key] = value;
    }
    rmSync(dir, { recursive: true, force: true });
  }
});

test("resolveKokoroRuntime derives bundled server paths and honors env overrides", () => {
  const saved = { SERVER_PYTHON: process.env.SERVER_PYTHON, SKILLS_DIR: process.env.SKILLS_DIR };
  try {
    delete process.env.SERVER_PYTHON;
    delete process.env.SKILLS_DIR;
    const defaults = resolveKokoroRuntime();
    assert.match(defaults.skillsDir, /server[\\/]\.agents[\\/]skills$/);
    assert.match(
      defaults.serverPython,
      process.platform === "win32"
        ? /server[\\/]\.venv[\\/]Scripts[\\/]python\.exe$/
        : /server[\\/]\.venv[\\/]bin[\\/]python$/,
    );

    process.env.SERVER_PYTHON = "/custom/python";
    process.env.SKILLS_DIR = "/custom/skills";
    assert.deepEqual(resolveKokoroRuntime(), {
      serverPython: "/custom/python",
      skillsDir: "/custom/skills",
    });
  } finally {
    for (const [key, value] of Object.entries(saved)) {
      if (value === undefined) delete process.env[key];
      else process.env[key] = value;
    }
  }
});

test("synthesizeOne reports a missing kokoro_tts.py", async () => {
  const dir = mkdtempSync(join(tmpdir(), "tts-kokoro-missing-"));
  const saved = { SERVER_PYTHON: process.env.SERVER_PYTHON, SKILLS_DIR: process.env.SKILLS_DIR };
  try {
    process.env.SERVER_PYTHON = join(dir, "python");
    process.env.SKILLS_DIR = join(dir, "skills");
    const result = await synthesizeOne({
      text: "hi",
      voiceId: "zf_001",
      wavAbs: join(dir, "line.wav"),
      hyperframesDir: dir,
    });
    assert.equal(result.ok, false);
    assert.match(result.error, /kokoro_tts\.py not found/);
  } finally {
    for (const [key, value] of Object.entries(saved)) {
      if (value === undefined) delete process.env[key];
      else process.env[key] = value;
    }
    rmSync(dir, { recursive: true, force: true });
  }
});
