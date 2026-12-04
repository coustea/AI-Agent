# Stable Audio 3 背景音乐

BGM 只通过独立 `server/.tools/stable-audio-3` 环境中的 Stable Audio 3 CLI 生成。
部署安装与下载模型见[项目 README](../../../../../../README.md#bgm-背景音乐stable-audio-3)。
生成任务使用 `uv run --no-sync --offline` 和 `HF_HUB_OFFLINE=1`，不会安装依赖或下载权重。

## 模型与设备

- `small-music`：CPU / Apple Silicon，单次最长 120 秒。
- `medium`：CUDA，单次最长 380 秒；本项目自动选择阈值为约 12 GB 显存。
- 自动模式先检测设备；也可在请求的 `bgm.model` / `bgm.device` 中指定，或通过管线 `--model` / `--device` 覆盖。
- 超过单次时长上限时生成一段音乐，用 FFmpeg 循环并淡入淡出以覆盖整片。
- 缓存固定使用 `server/models/hf`（部署时和运行时必须一致）。

## 使用

设置 `audio_request.json.bgm.prompt` 描述曲风、情绪、节奏，`duration_s` 覆盖整片。
通过 [audio-pipeline / video-finalize](pipeline.md) 调用，不直接另建生成流程。

输出为 `assets/bgm/track.wav`，默认底音量 `0.12`。装配脚本在旁白期间把 BGM 自动化增益设为 `0.25`，旁白后恢复；完整属性见 [mixing.md](../../references/mixing.md)。

项目或权重缺失、CLI 非零退出、无输出音频、循环失败均阻止交付。不改用其他音乐供应商或兜底曲库。
CLI 参数依据 [Stable Audio 3 官方实现](https://github.com/Stability-AI/stable-audio-3/blob/main/stable_audio_3/cli.py)。
