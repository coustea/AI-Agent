import { test } from "node:test";
import assert from "node:assert/strict";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { spawnSync } from "node:child_process";
import { dirname, join } from "node:path";
import { tmpdir } from "node:os";
import { fileURLToPath } from "node:url";

const HERE = dirname(fileURLToPath(import.meta.url));
function withProject(fn) {
  const dir = mkdtempSync(join(tmpdir(), "media-pipeline-"));
  const project = join(dir, "project");
  const bin = join(dir, "bin");
  mkdirSync(project);
  mkdirSync(bin);
  writeFileSync(join(project, "index.html"), '<body><main data-duration="10"></main><!-- hf-audio:begin --><audio id="vo-old"></audio><!-- hf-audio:end --></body>');
  const command = (name, source) => writeFileSync(join(bin, name), `#!${process.execPath}\n${source}`, { mode: 0o755 });
  command("npx", 'const fs=require("node:fs"); const args=process.argv.slice(2); if(args[0]!=="--no-install") process.exit(2); if(args[2]==="check") process.exit(process.env.CHECK_FAIL ? 1 : 0); if (!process.env.NO_RENDER_OUTPUT) fs.writeFileSync(args[args.indexOf("--output")+1], "rendered");');
  command("ffmpeg", 'const fs=require("node:fs"); if (!process.argv.includes("-an")) process.exit(2); fs.writeFileSync(process.argv.at(-1), "muted");');
  command("ffprobe", 'const fs=require("node:fs"); const muted=fs.readFileSync(process.argv.at(-1), "utf8")==="muted"; console.log(muted ? "video" : "video\\naudio");');
  const run = (script, args, env = {}) => spawnSync(process.execPath, [join(HERE, script), ...args], {
    cwd: dir, encoding: "utf8", env: { ...process.env, PATH: bin, WORKSPACE: dir, SERVER_PYTHON: "", SKILLS_DIR: "", ...env },
  });
  try { fn({ dir, project, run, command }); }
  finally { rmSync(dir, { recursive: true, force: true }); }
}

test("--silent clears mounted audio without requiring request or metadata", () => {
  withProject(({ project, run }) => {
    const result = run("audio-pipeline.mjs", ["--project", project, "--silent"]);
    assert.equal(result.status, 0, result.stderr);
    assert.doesNotMatch(readFileSync(join(project, "index.html"), "utf8"), /vo-old/);
    assert.equal(existsSync(join(project, "audio_meta.json")), false);
  });
});

test("silent finalize renders, strips and verifies audio before delivery", () => {
  withProject(({ dir, project, run }) => {
    const result = run("video-finalize.mjs", ["--project", project, "--silent", "--name", "clip.mp4"]);
    assert.equal(result.status, 0, result.stderr);
    assert.equal(readFileSync(join(dir, "output/clip.mp4"), "utf8"), "muted");
    assert.equal(JSON.parse(readFileSync(join(project, "audio_report.json"))).ok, true);
    assert.doesNotMatch(readFileSync(join(project, "index.html"), "utf8"), /vo-old/);
  });
});

test("finalize refuses an old render when this render produced no output", () => {
  withProject(({ dir, project, run }) => {
    mkdirSync(join(project, "renders"));
    writeFileSync(join(project, "renders/clip.mp4"), "old");
    writeFileSync(join(project, "renders/other.mp4"), "also old");
    const result = run("video-finalize.mjs", ["--project", project, "--silent", "--name", "clip.mp4"], { NO_RENDER_OUTPUT: "1" });
    assert.notEqual(result.status, 0);
    assert.match(result.stderr, /render did not produce/);
    assert.equal(existsSync(join(dir, "output/clip.mp4")), false);
  });
});

test("a narration failure prevents rendering and delivery", () => {
  withProject(({ dir, project, run }) => {
    writeFileSync(join(project, "audio_request.json"), JSON.stringify({ lines: [{ id: "01", text: "test" }] }));
    const result = run("video-finalize.mjs", ["--project", project]);
    assert.notEqual(result.status, 0);
    assert.match(result.stderr, /TTS failed/);
    assert.equal(existsSync(join(project, "renders")), false);
    assert.equal(existsSync(join(dir, "output")), false);
  });
});

test("a failed composition check prevents rendering and delivery", () => {
  withProject(({ dir, project, run }) => {
    const result = run("video-finalize.mjs", ["--project", project, "--silent"], { CHECK_FAIL: "1" });
    assert.notEqual(result.status, 0);
    assert.match(result.stderr, /hyperframes check failed/);
    assert.equal(existsSync(join(project, "renders")), false);
    assert.equal(existsSync(join(dir, "output")), false);
  });
});

test("assembly replaces its block, uses the supplied starts and escapes automation JSON", () => {
  withProject(({ project, run }) => {
    writeFileSync(join(project, "audio_meta.json"), JSON.stringify({
      voices: [{ id: "01", path: "assets/voice/01.wav", duration_s: 2 }],
      bgm: { path: "assets/bgm/track.wav", duration_s: 10, volume: 0.12 }, sfx: [],
    }));
    const args = ["--meta", join(project, "audio_meta.json"), "--comp", join(project, "index.html"), "--starts", "1"];
    assert.equal(run("audio-assemble.mjs", args).status, 0);
    assert.equal(run("audio-assemble.mjs", args).status, 0);
    const html = readFileSync(join(project, "index.html"), "utf8");
    assert.equal((html.match(/id="vo-01"/g) ?? []).length, 1);
    assert.match(html, /id="vo-01" class="clip" data-start="1"/);
    const json = /data-automation="([^"]+)"/.exec(html)[1].replaceAll("&quot;", '"');
    assert.equal(JSON.parse(json).lanes[0].target, "volume");
  });
});

test("video-finalize rejects --project inside output directory", () => {
  withProject(({ dir, run }) => {
    const insideOutput = join(dir, "output", "video-src");
    mkdirSync(insideOutput, { recursive: true });
    writeFileSync(join(insideOutput, "index.html"), '<body><main data-duration="5"></main></body>');
    const result = run("video-finalize.mjs", ["--project", insideOutput, "--silent"]);
    assert.notEqual(result.status, 0);
    assert.match(result.stderr, /\.temp\/video/);
    assert.equal(existsSync(join(dir, "output", "video.mp4")), false);
  });
});

test("video-finalize auto-routes .temp projects to workspace root output when WORKSPACE and --output are unset", () => {
  withProject(({ dir, run }) => {
    const tempProject = join(dir, ".temp", "video", "demo");
    mkdirSync(tempProject, { recursive: true });
    writeFileSync(join(tempProject, "index.html"), '<body><main data-duration="5"></main></body>');
    const result = run("video-finalize.mjs", ["--project", tempProject, "--silent", "--name", "clip.mp4"], { WORKSPACE: "" });
    assert.equal(result.status, 0, result.stderr);
    assert.equal(readFileSync(join(dir, "output", "clip.mp4"), "utf8"), "muted");
  });
});
