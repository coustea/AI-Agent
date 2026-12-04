# Kokoro 旁白

唯一实现是 [kokoro-tts](../../../kokoro-tts/SKILL.md) 随包脚本。音频引擎通过 `$SERVER_PYTHON` 调用它，不另写推理程序。
模型、音色和依赖的安装见[项目 README](../../../../../../README.md#kokoro-tts-配置与模型)。

## 请求

在管线请求中设置 `lang`、`voice`、`speed`、`lines`，完整结构见 [pipeline.md](pipeline.md)。

- 中文默认 `zf_001`，英文默认 `am_michael`；其他语言必须显式选择本地存在的音色。
- 同一视频保持一致音色、语速；讲解稿使用自然口语，不包含 Markdown、HTML 或动画指令。
- 每个场景在 `lines` 中使用一个条目，一次调用完成该场景的讲解稿，不拆成逐句模型加载。
- 引擎逐场景调用，TTS 子进程默认最多并发 4 个；内存不足时设置 `HYPERFRAMES_TTS_CONCURRENCY=1`。

列出实际音色：

```bash
"$SERVER_PYTHON" "$SKILLS_DIR/kokoro-tts/scripts/kokoro_tts.py" --list-voices
```

## 结果

- 24 kHz、16-bit、单声道 WAV，写入项目 `assets/voice/<id>.wav`。
- `duration_s` 是实测音频时长；`words` 来自脚本输出的句级 `segments`，每项有 `id`、`text`、`start`、`end`，不是逐词对齐。字幕使用真实时间，不按字符数伪造时间戳。
- 先用实际语音时长确定场景长度和起点，不能先固定画面再截断语音。
- 脚本、模型缺失或调用失败则停止管线；修复实际错误后重试，不切换其他 TTS 或交付静音成品。
