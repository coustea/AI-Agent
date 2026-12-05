# 配音与音效装配

使用项目脚本生成并挂载音轨，不手写或叠加另一套音轨装配流程。

| 音轨 | HTML id | 音量 | 分组 |
| --- | --- | --- | --- |
| Kokoro 旁白 | `vo-<id>` | `1` | `voiceover` |
| 离线音效 | `sfx-<id>-<序号>` | `0.35` | `sfx` |

旁白通过 `--starts` 对齐场景起点；未指定时按顺序连续播放。音效起点为对应旁白起点加 `offset_s`，只用于可见动作，避免遮盖旁白。需要时使用 `data-fade-in`、`data-fade-out` 设置边缘淡入淡出。

## 字幕同步

`audio_meta.json` 的 `voices[].words` 保存 Kokoro 真实的句级 `start/end`，不是逐词对齐。字幕绝对时间为句级起止时间加对应旁白的场景起点。使用 HTML/CSS 字幕元素与 GSAP 控制显示，不估算固定字速；先确认配音时长，再调整场景，避免字幕或旁白被截断。

## 执行与验收

```bash
node "$SKILLS_DIR/media-use/scripts/audio-pipeline.mjs" \
  --project "$WORKSPACE/.temp/video/<slug>" --request audio_request.json --starts 0,10.8,22.9
```

`audio-assemble.mjs` 每次替换 `<!-- hf-audio:begin -->` 与 `<!-- hf-audio:end -->` 之间的受管音轨块，重复装配不会增加重复音轨。

最终使用 `video-finalize.mjs` 完成装配、HyperFrames 检查与渲染、FFmpeg/ffprobe 验收。验收检查旁白与音效挂载、成品音轨、旁白窗口可听见及完整时长；试听与字幕同步仍由 Agent 验收。

仅在全部验收通过后交付 `$WORKSPACE/output/<name>.mp4`。最终回复直接交付 MP4，工程文件与渲染中间结果保留在 `.temp/`。
