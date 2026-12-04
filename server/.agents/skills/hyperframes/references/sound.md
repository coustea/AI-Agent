# Sound

Sound is half of how a film feels, and the viewer notices a silent one before any
frame. In this project, audio is not optional for a talking video.

## 1. The default

- **An explainer, tutorial, demo or recap over about 15 s gets narration + a music
  bed + sound effects on visible actions.** This is the project default, not a
  suggestion: do not ship one without all three.
- **Silent only on an explicit request** ("no sound" / "muted"); then say in the delivery note that it is silent by request.
- **Each storyline says its sound** in one line (`story.md` §2): the bed's feel and
  tempo, the one moment the music changes, which actions get effects.
- **Short pieces** (a title card, a sting under 10 s) follow the request and the
  footage; narration still wins when the request is a teaching clip.

## 2. The clock

- **Narrated**: the voice is the clock. Time each beat's start to its anchor word;
  text lands on the word that says it.
- **Music only**: the music is the clock. Land the payoff and the mark on its strong
  beats (`npx hyperframes beats`, then `film.md` "On music").
- Let the sound act out the story when it fits: the old way sits near silence, the
  music opens when the product appears; the music holds back until the payoff.

## 3. Music

- The only BGM source in this project is **Stable Audio 3** (`/media-use`,
  `audio/references/bgm.md`). Prompt with the film's feel and tempo, not its subject
  ("tense minimal pulse building to a bright drop, 120 bpm").
- Enter at the track's strongest bar, not a quiet intro; end on a bar line with a
  short fade under the end card.
- **There is no silent fallback.** If the Stable Audio project or model is missing,
  generation fails and the pipeline stops. Fix the installation; do not deliver a
  cut without music unless the user asked for silence.

## 4. Effects

Few and exact: every effect has a cause on screen, and too many read as a template.

| Sound             | Only on                                        |
| ----------------- | ---------------------------------------------- |
| click             | a real cursor click on screen                  |
| whoosh            | a scene cut, or a large card moving fast       |
| soft key tick     | text arriving letter by letter or line by line |
| pop               | a badge, chip or number landing                |
| riser into impact | the payoff or the mark, once in the film       |

- Place a clip so its peak lands one frame after its picture (light arrives before
  sound; a sound early feels wrong sooner than one late): `npx hyperframes audio
  <file> --json` reports where it hits.
- Each hit sits 3–6 dB over the bed; a bed with most of its energy under 150 Hz plays
  as nothing on a phone speaker.
- Rotate two or three takes of a repeated sound; the same whoosh on every cut is the
  most common tell.
- Over strong music, a typing-heavy film can drop the clicks and keys.

## 5. Levels

- Narration at 1.0; BGM under it at about `0.12` (−18 dB); SFX at about `0.35`.
- `audio-assemble.mjs` writes a `data-automation` volume lane that ducks the bed to
  `0.25` while anyone speaks, then restores it.
- Nothing clips. Keep each file's true peak at −1 dBTP or lower and the mix around
  −16 to −14 LUFS for social; `npx hyperframes normalize-audio` matches levels.
- After render, `audio-verify.mjs` checks the stream, the whole-track loudness, and
  compares a narration window with a BGM-only tail when one is available. See
  `media-use/audio/references/pipeline.md` for the exact checks; numerical checks do not replace listening.
