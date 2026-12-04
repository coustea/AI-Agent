# Agent skills

All application agents load skills from this directory. Install dependencies during deployment, not during generation.

- `pptx`: https://github.com/anthropics/skills/tree/fa0fa64bdc967915dc8399e803be67759e1e62b8/skills/pptx (complete upstream directory, including LICENSE.txt). Replace the directory from a pinned revision to update; run the PPT smoke test afterwards.
- `hyperframes`, `hyperframes-cli`, `hyperframes-registry`: official HyperFrames skills; keep their instructions, scripts, templates and references read-only. Project adaptations belong in agent prompts and the project-maintained `media-use` and `kokoro-tts` skills.
- `media-use`: project-maintained audio and video delivery pipeline: Kokoro narration, Stable Audio 3 BGM, bundled offline SFX, render and verification. Its instructions and scripts are maintained together; it is not the upstream media acquisition skill.
- `kokoro-tts`: project-maintained skill for the fixed local Kokoro implementation. The runner is bundled at `kokoro-tts/scripts/kokoro_tts.py`; model files live in `server/models/kokoro/` and are installed by the user, never downloaded by a normal agent task.

Project output conventions belong in agent prompts and project-maintained workflows.

## Video workflow

Video tasks use only HyperFrames, HTML/CSS/SVG, GSAP, local Kokoro narration,
Stable Audio 3 music, bundled offline SFX and FFmpeg/ffprobe verification.
Read `hyperframes/SKILL.md` and `media-use/SKILL.md` before choosing commands.
Use `media-use/scripts/video-finalize.mjs` to check, render, verify and deliver.
Do not install another animation runtime or substitute a TTS provider when a dependency is missing.
The owning agent uses `write_todos` and delegates bounded subtasks with `task` for complex work, then integrates and verifies the result.

## TTS override

All voiceover and narration use the project Kokoro script described by `kokoro-tts`. The project `media-use` pipeline calls that script directly; the upstream CLI TTS is not part of this workflow. Do not run the built-in TTS, Edge-TTS, gTTS, HeyGen, ElevenLabs, Gemini TTS or browser SpeechSynthesis.

## PPT runtime

Run `npm ci` at the repository root and `uv sync` in `server/`. Install LibreOffice (`soffice`), Poppler (`pdftoppm`) and Chinese fonts (e.g. Noto Sans CJK) in the deployment image; ensure they are on the backend process PATH. Do not rely on an IDE's bundled executables in production. The official scripts use the backend Python environment. `markitdown[pptx]` retains python-pptx as a parsing dependency, not as a generation engine.

Each run writes its own directory and LibreOffice profile. Native PPTX objects remain editable; PDF and PNGs are preview artifacts. Rendering requires the same fonts as authoring.

Checks: `uv run pytest tests/shared/test_ppt_agent.py -q` and `npm run build`. A deployment smoke check must generate a real deck with Node, run `scripts/office/validate.py`, convert it with `scripts/office/soffice.py`, then rasterize it with `pdftoppm`.

On a macOS headless LibreOffice build that does not discover system CJK fonts, copy the selected font into the run's `lo-profile/user/fonts/` before conversion (use a byte copy, not preservation of macOS file flags). This was verified with `/System/Library/Fonts/Hiragino Sans GB.ttc`. Merely setting the font name or `SAL_FONTPATH` was insufficient in the tested runtime.
