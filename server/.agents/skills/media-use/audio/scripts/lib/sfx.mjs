// sfx.mjs — sound effects from the bundled offline library (assets/sfx).
//
// There is no network path: a cue is matched against the 19-file library by
// manifest key, file name or slug, and the file is copied into the project.
// A cue that matches nothing is skipped with an anomaly; SFX never blocks a
// render. Every cue sits at volume 0.35, under voice and BGM.

import { copyFileSync, existsSync, mkdirSync, readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

export const BUNDLED_SFX_DIR = join(
  dirname(fileURLToPath(import.meta.url)),
  "..",
  "..",
  "assets",
  "sfx",
);
const SFX_VOLUME = 0.35;
const slug = (s) =>
  s
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, 40) || "x";
const r3 = (x) => Number(x.toFixed(3));

/** Lookups by manifest key, file basename and slug of either; { error } when unusable. */
function loadBundledLibrary(sfxLibDir) {
  const manifestPath = join(sfxLibDir, "manifest.json");
  if (!existsSync(manifestPath)) return { error: `no bundled SFX library at ${sfxLibDir}` };
  let manifest;
  try {
    manifest = JSON.parse(readFileSync(manifestPath, "utf8"));
  } catch (e) {
    return { error: `bundled SFX manifest parse failed (${e.message})` };
  }
  const byKey = new Map();
  for (const [key, entry] of Object.entries(manifest)) {
    if (!entry?.file || !isFinite(entry.duration)) continue;
    const rec = { key, file: entry.file, duration: entry.duration };
    byKey.set(key, rec);
    byKey.set(entry.file, rec);
    byKey.set(slug(key), rec);
    byKey.set(slug(entry.file.replace(/\.\w+$/, "")), rec);
  }
  return { byKey };
}

/**
 * Resolve cues [{ id, name }] against the bundled library.
 *
 * Returns { sfx: [{ id, name, file, source, offset_s, duration_s, volume }], anomalies }.
 */
export function resolveSfx({ cues, hyperframesDir, sfxLibDir = BUNDLED_SFX_DIR }) {
  const sfx = [];
  const anomalies = [];
  const destDir = join(hyperframesDir, "assets", "sfx");
  const library = loadBundledLibrary(sfxLibDir);

  // The same effect named twice in one line resolves once.
  const seen = new Set();
  for (const cue of cues) {
    const id = String(cue.id);
    const name = String(cue.name).trim();
    if (!name || seen.has(`${id}:${name}`)) continue;
    seen.add(`${id}:${name}`);

    if (library.error) {
      anomalies.push(`sfx "${name}" (id ${id}): ${library.error} — skipped`);
      continue;
    }
    const hit = library.byKey.get(name) ?? library.byKey.get(slug(name));
    if (!hit) {
      const known = [...new Set([...library.byKey.values()].map((v) => v.key))].slice(0, 8).join(", ");
      anomalies.push(`sfx "${name}" (id ${id}): not in bundled library — skipped (have: ${known}…)`);
      continue;
    }
    const src = join(sfxLibDir, hit.file);
    if (!existsSync(src)) {
      anomalies.push(
        `sfx "${name}" (id ${id}): bundled file ${hit.file} missing from the offline library ` +
          `(${sfxLibDir}) — skipped. Reinstall the media-use skill to restore assets/sfx/*.mp3.`,
      );
      continue;
    }
    mkdirSync(destDir, { recursive: true });
    const file = `assets/sfx/${hit.file}`;
    copyFileSync(src, join(hyperframesDir, file));
    sfx.push({
      id,
      name,
      file,
      source: "local",
      offset_s: 0,
      duration_s: r3(hit.duration),
      volume: SFX_VOLUME,
    });
  }
  return { sfx, anomalies };
}
