---
name: media-use
description: 生成或修改视频时必读的项目制作流程：HyperFrames 画面、GSAP 动画、Kokoro 配音、同步字幕、离线音效、FFmpeg 校验与 MP4 交付。
---

# 视频音频制作

当前技能负责固定音频管线和视频交付。画面使用 HTML/CSS/SVG + GSAP，渲染只使用本地 HyperFrames。音轨只包含本地 Kokoro 旁白和随包动作音效，不添加其他音轨或调用其他音频生成模型。

`hyperframes`、`hyperframes-cli`、`hyperframes-registry` 是只读的官方技能；本项目的固定流程在本技能中维护，不修改官方脚本、模板和参考文件。官方提供的其他运行时或配音方案不用于本项目。命令使用预装 CLI：`npx --no-install hyperframes`；本地 GSAP 准备见 [pipeline.md](audio/references/pipeline.md#本地-gsap)。

实际执行视频制作或修改的智能体先读取 `/skills/hyperframes/SKILL.md` 与本技能；需要配音时读取 `/skills/kokoro-tts/SKILL.md` 并使用现成脚本。复用当前上下文中已完整读取的指引。文件工具使用 `/skills/` 虚拟路径，Shell 使用 `execution_paths.shell_skills` 中的真实目录。

禁止使用 Edge TTS（`edge-tts` / `edge_tts`）、其他在线 TTS、`hyperframes tts` 或更换动画与渲染库。

| 能力 | 唯一实现 | 按需阅读 |
| --- | --- | --- |
| 旁白 | 本地 Kokoro，调用 `kokoro-tts/scripts/kokoro_tts.py` | [tts.md](audio/references/tts.md) |
| 音效 | 随包 19 个离线 SFX | [sfx.md](audio/references/sfx.md) |
| 请求、时间轴、渲染与验收 | 项目音频管线 | [pipeline.md](audio/references/pipeline.md) |
| 配音与音效音量、淡入淡出 | HyperFrames 音频属性 | [mixing.md](references/mixing.md) |

## 执行流程

Shell 原生继承宿主机系统 `PATH` 与 `HOME`，后端不在代码中注入业务环境变量；执行音频与渲染管线时可导出 `WORKSPACE` 或传递 `--output "$WORKSPACE/output"` 指定成品目录（当 `--project` 位于 `$WORKSPACE/.temp/...` 下且未传 `--output`/`WORKSPACE` 时，`video-finalize.mjs` 会自动交付到 `$WORKSPACE/output`；`media-preflight.py` 与 `tts.mjs` 在未显式设置时也会自动推导随包 `server/` 与 `skills/` 路径）。

### 端到端直出 MP4 与目录隔离
- 覆盖官方 `hyperframes` 中关于“给出 3 个剧情提案等待选择”及“停在 Studio 预览等待审批”的桌面端交互规则：本平台用户没有 Studio 预览入口，只要要求生成视频，就必须直接完成全流程并交付包含 Kokoro 旁白 + 同步字幕 + 离线音效的完整 `.mp4` 视频。
- 不启动 `hyperframes preview` 或后台预览，不以渲染步骤或脚本替代实际出片。用户明确只要文案、分镜或工程时，按指定的交付范围执行。
- 工程目录一律放在 `$WORKSPACE/.temp/video/<slug>`（例如 `$WORKSPACE/.temp/video/demo`）；**严禁**将 `index.html`、`compositions/`、`assets/`、`preview/`、`renders/` 等中间源码写入 `$WORKSPACE/output/`，只允许由 `video-finalize.mjs` 将通过全部校验的最终 `.mp4` 复制到 `$WORKSPACE/output/<name>.mp4`。

1. 先运行预检：确认工具（`ffmpeg`/`ffprobe`/`node`/`npx`/`hyperframes`）、Kokoro 与离线 SFX 均就绪；若任一关键依赖或模型缺失，报告真实阻塞并停止（安装属于部署工作，见[项目 README](../../../../README.md#一键安装脚本)，生成任务不下载模型或安装依赖）。
2. 在 `$WORKSPACE/.temp/video/<slug>` 编写 `audio_request.json` 与分镜规划；先运行 `audio-pipeline.mjs` 或 `kokoro_tts.py` 取得真实旁白时长，再据此确定各场景起点（`--starts`）与总时长，避免画面截断语音。
3. 使用 `audio_meta.json` 中的 `voices[].words` 句级时间与对应 `--starts` 偏移生成字幕，让字幕与真实旁白同步；再复制本地 GSAP（见 [pipeline.md](audio/references/pipeline.md#本地-gsap)），编写 `index.html` 与 `compositions/`，执行 `npx --no-install hyperframes check --json` 及关键帧自查。
4. 运行 `video-finalize.mjs` 一键完成音频装配、HyperFrames 渲染、FFmpeg/ffprobe 音轨与响度校验，并自动将成品复制到 `$WORKSPACE/output/<name>.mp4`。完成后直接交付该 `.mp4` 文件，由前端展示；不得以 HTML、工程目录、预览帧、渲染目录或执行命令作为最终答复。详细请求结构与分步命令见 [pipeline.md](audio/references/pipeline.md)。

```bash
"$SERVER_PYTHON" "$SKILLS_DIR/media-use/scripts/media-preflight.py" --pretty

node "$SKILLS_DIR/media-use/scripts/video-finalize.mjs" \
  --project "$WORKSPACE/.temp/video/<slug>" --name "video.mp4" --starts 0,10.8,22.9
```

- 大于约 15 秒的讲解、教学、演示视频默认包含中文旁白、同步字幕，以及与可见动作对应的音效。
- 旁白生成失败就停止交付，不切换供应商、不跳过配音、不把失败改为静音。
- 只有用户明确要求静音时才传 `--silent`，交付时说明；成品必须没有音轨。
- 成品通过校验后复制到 `$WORKSPACE/output/`。不要绕过管线直接交付 `renders/` 中的文件。
- 图像、Logo、抠像、转写、调色和 LUT 不属于本技能。
