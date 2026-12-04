import { test } from "node:test";
import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, writeFileSync, existsSync, rmSync } from "node:fs";
import { join } from "node:path";
import { tmpdir } from "node:os";
import { BUNDLED_SFX_DIR, resolveSfx } from "./sfx.mjs";

async function withDirs(fn) {
  const root = mkdtempSync(join(tmpdir(), "hf-sfx-"));
  const libDir = join(root, "lib");
  const projDir = join(root, "proj");
  mkdirSync(libDir, { recursive: true });
  mkdirSync(projDir, { recursive: true });
  try {
    return await fn({ libDir, projDir });
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
}

const library = (libDir, names, withFiles = true) => {
  const manifest = {};
  for (const name of names) {
    manifest[name] = { file: `${name}.mp3`, duration: 0.5 };
    if (withFiles) writeFileSync(join(libDir, `${name}.mp3`), `library ${name}`);
  }
  writeFileSync(join(libDir, "manifest.json"), JSON.stringify(manifest));
};

test("a present bundled file is copied into the project and referenced", async () => {
  await withDirs(({ libDir, projDir }) => {
    library(libDir, ["whoosh"]);
    const { sfx, anomalies } = resolveSfx({
      cues: [{ id: "s1", name: "whoosh" }],
      hyperframesDir: projDir,
      sfxLibDir: libDir,
    });
    assert.deepEqual(sfx, [
      {
        id: "s1",
        name: "whoosh",
        file: "assets/sfx/whoosh.mp3",
        source: "local",
        offset_s: 0,
        duration_s: 0.5,
        volume: 0.35,
      },
    ]);
    assert.deepEqual(anomalies, []);
    assert.equal(existsSync(join(projDir, "assets/sfx/whoosh.mp3")), true);
  });
});

test("a cue matches the manifest key, the file name and the slug", async () => {
  await withDirs(({ libDir, projDir }) => {
    library(libDir, ["ui click"]);
    for (const name of ["ui click", "ui-click", "ui click.mp3"]) {
      const { sfx } = resolveSfx({
        cues: [{ id: "1", name }],
        hyperframesDir: projDir,
        sfxLibDir: libDir,
      });
      assert.equal(sfx[0]?.file, "assets/sfx/ui click.mp3", name);
    }
  });
});

test("a matched-but-missing bundled file yields an anomaly and no dangling entry", async () => {
  await withDirs(({ libDir, projDir }) => {
    library(libDir, ["whoosh"], false);
    const { sfx, anomalies } = resolveSfx({
      cues: [{ id: "s1", name: "whoosh" }],
      hyperframesDir: projDir,
      sfxLibDir: libDir,
    });
    assert.deepEqual(sfx, []);
    assert.match(anomalies[0], /missing from the offline library/);
    assert.equal(existsSync(join(projDir, "assets/sfx/whoosh.mp3")), false);
  });
});

test("an unknown cue is reported, not fatal", async () => {
  await withDirs(({ libDir, projDir }) => {
    library(libDir, ["whoosh"]);
    const { sfx, anomalies } = resolveSfx({
      cues: [{ id: "s1", name: "definitely-not-a-real-sfx" }],
      hyperframesDir: projDir,
      sfxLibDir: libDir,
    });
    assert.deepEqual(sfx, []);
    assert.match(anomalies[0], /not in bundled library/);
  });
});

test("a missing library reports one anomaly per cue", async () => {
  await withDirs(({ projDir }) => {
    const { sfx, anomalies } = resolveSfx({
      cues: [
        { id: "1", name: "whoosh" },
        { id: "2", name: "pop" },
      ],
      hyperframesDir: projDir,
      sfxLibDir: join(projDir, "nowhere"),
    });
    assert.deepEqual(sfx, []);
    assert.equal(anomalies.length, 2);
    assert.match(anomalies[0], /no bundled SFX library/);
  });
});

test("the same effect named twice in one line resolves once", async () => {
  await withDirs(({ libDir, projDir }) => {
    library(libDir, ["whoosh"]);
    const { sfx } = resolveSfx({
      cues: [
        { id: "1", name: "whoosh" },
        { id: "1", name: "whoosh" },
        { id: "2", name: "whoosh" },
      ],
      hyperframesDir: projDir,
      sfxLibDir: libDir,
    });
    assert.deepEqual(
      sfx.map(({ id, file }) => [id, file]),
      [
        ["1", "assets/sfx/whoosh.mp3"],
        ["2", "assets/sfx/whoosh.mp3"],
      ],
    );
  });
});

test("the shipped library resolves from the skill's own assets directory", async () => {
  const projDir = mkdtempSync(join(tmpdir(), "hf-sfx-shipped-"));
  try {
    assert.ok(existsSync(join(BUNDLED_SFX_DIR, "manifest.json")));
    const { sfx, anomalies } = resolveSfx({
      cues: [{ id: "1", name: "whoosh" }],
      hyperframesDir: projDir,
    });
    assert.equal(sfx.length, 1, anomalies.join("; "));
    assert.equal(sfx[0].source, "local");
    assert.ok(existsSync(join(projDir, sfx[0].file)));
  } finally {
    rmSync(projDir, { recursive: true, force: true });
  }
});
