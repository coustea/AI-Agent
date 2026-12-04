---
name: kokoro-tts
description: 使用本地 Kokoro 模型生成中文、英文及中英文混合语音，适用于文本转语音、视频配音、教学讲解、旁白及有声内容生成。通过后端已配置的共享 Python 环境执行预置推理脚本。
---

# Kokoro TTS

系统唯一语音合成实现是本技能随包脚本 [scripts/kokoro_tts.py](scripts/kokoro_tts.py)，使用本地 `hexgrad/Kokoro-82M-v1.1-zh` 模型与本地音色。先检查系统已有依赖、模型和可用解释器；已有则直接复用。缺少资源时报告部署阻塞，不另写 TTS 推理程序，也不改用其他 TTS 方案或模型。

## 执行方式

先通过 Bash 查询实际可用的后端解释器：根据 `execution_paths.project` 检查已有的 `.venv/bin/python`，不要假设必须使用 uv 或某个固定启动器。

在打开本技能后，于当前会话工作区通过 `execute` 运行。以下 `$SERVER_PYTHON`、`$SKILLS_DIR` 需先根据查询结果和 `execution_paths.shell_skills` 在同次命令中自行设置，后端不注入这些变量：

```bash
"$SERVER_PYTHON" "$SKILLS_DIR/kokoro-tts/scripts/kokoro_tts.py" \
  --text-file .temp/audio/<slug>/scene_01.txt \
  --output .temp/audio/<slug>/scene_01.wav \
  --voice zf_001 \
  --speed 1.0 \
  --device auto
```

- `execution_paths.shell_skills` 提供真实技能目录；模型仍位于后端 `models/kokoro/`；不要猜测或硬编码个人路径。
- `--output` 与 `--text-file` 必须位于当前会话工作区；脚本会拒绝越界路径。
- 用户需要的独立语音最终成品放 `output/<name>.wav`（或转码后的 `output/<name>.mp3`）；讲解稿与过程音频放 `.temp/audio/<slug>/`；视频配音等中间素材放 `.temp/video/<slug>/assets/`。
- 每次调用只加载一次模型；一个讲解稿内的所有句子在一次调用中完成，不要逐句反复启动脚本。

常用参数：

```bash
# 直接传入文本生成独立音频成品
"$SERVER_PYTHON" "$SKILLS_DIR/kokoro-tts/scripts/kokoro_tts.py" \
  --text "今天我们来学习 Worker Pool。" --output output/intro.wav

# 查看真实存在的本地音色
"$SERVER_PYTHON" "$SKILLS_DIR/kokoro-tts/scripts/kokoro_tts.py" --list-voices

# 指定音色、语速与设备（写入视频中间素材目录）
"$SERVER_PYTHON" "$SKILLS_DIR/kokoro-tts/scripts/kokoro_tts.py" \
  --text-file .temp/video/<slug>/assets/narration/scene_02.txt --output .temp/video/<slug>/assets/audio/scene_02.wav \
  --voice zm_010 --speed 1.1 --device cpu
```

`--device` 支持 `auto`、`cpu`、`cuda`、`mps`，默认 `auto`。普通任务直接用 `auto`，不要为每段音频重复探测硬件。需要判断显卡或显存时，可按需通过 `execute` 查询：

```bash
"$SERVER_PYTHON" -c 'import torch; print(torch.__version__, torch.cuda.is_available(), torch.backends.mps.is_available())'
ffmpeg -encoders | grep -E 'nvenc|videotoolbox|vaapi|qsv'
```

只有用户明确指定设备或 `auto` 出现真实资源问题时才调整；显式指定却不可用会直接报错，不会无限尝试设备组合。

## 返回结果

脚本把日志写入 stderr，把 JSON 写入 stdout：

```json
{
  "path": ".temp/audio/<slug>/scene_01.wav",
  "duration": 8.52,
  "sample_rate": 24000,
  "voice": "zf_001",
  "device": "cpu",
  "format": "wav",
  "segments": [{"text": "今天我们来学习 Worker Pool。", "start": 0.0, "duration": 2.3}]
}
```

- `duration` 来自实际 WAV 采样数，`segments` 是逐句真实起止时间，可直接用于字幕和场景时间轴，禁止再按字符数估算或伪造时间戳。
- 输出固定为 24 kHz、PCM 16-bit、单声道 WAV。用户要求 MP3 等格式时，先用脚本生成 WAV，再用 FFmpeg 转码，TTS 仍使用本脚本。
- 失败时脚本返回非零状态且不留下损坏的正式音频；根据 stderr 的真实错误处理，不伪造音频或时长。

## 讲解稿

- 使用自然、清晰的口语，按场景组织；同一视频保持同一音色和表达风格。
- 英文术语和缩写保留英文，中英文混合由模型处理；技术术语可先用中文解释再给英文原词。
- 不把 Markdown 标记、HTML 标签、大段源代码或动画设计指令写进讲解稿。
- 先生成配音并取得真实 `duration` / `segments`，再确定视频场景时长与字幕；不要先写死时间轴再裁剪音频。

## 禁止事项

- 禁止使用 Edge-TTS、gTTS、HeyGen TTS、ElevenLabs、Gemini TTS、浏览器 SpeechSynthesis、`npx --no-install hyperframes tts` 或其他未经项目配置的语音方案。
- 禁止搜索其他 TTS 库、下载其他 TTS 模型或修改推理脚本。
- 禁止无限重试、伪造音频、伪造时长或伪造字幕时间戳。
- 依赖或模型缺失时先检查系统已有资源；仍缺失则报告部署阻塞，不要改用其他 TTS。
