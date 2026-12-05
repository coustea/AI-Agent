# 视频音频管线

统一流程：预检（`media-preflight.py`） → 在 `$WORKSPACE/.temp/video/<slug>` 编写请求与分镜 → Kokoro 旁白 → 离线 SFX → 装配音轨 → HyperFrames check → 本地 HyperFrames 渲染 → FFmpeg/ffprobe 校验 → 交付 `$WORKSPACE/output/<name>.mp4`。

Shell 原生继承宿主机系统 `PATH`/`HOME`，后端不在代码中注入业务环境变量；导出 `WORKSPACE` 或传递 `--output "$WORKSPACE/output"` 以交付最终视频（当 `--project` 位于 `$WORKSPACE/.temp/...` 下且未传 `--output`/`WORKSPACE` 时，`video-finalize.mjs` 会自动交付到 `$WORKSPACE/output`；`media-preflight.py` 与 `tts.mjs` 在未设置 `SERVER_DIR`/`SKILLS_DIR`/`SERVER_PYTHON` 时也会自动推导随包路径）。工程源码和中间素材一律置于 `$WORKSPACE/.temp/video/<slug>`，严禁将源码/HTML/预览 PNG 直接写入 `$WORKSPACE/output/`。

## 本地 GSAP

使用 `command -v hyperframes` 定位已安装 CLI 并解析真实路径，从安装包的 `dist/vendor/npm/gsap@*/dist/gsap.min.js` 复制到当前视频项目的 `assets/vendor/gsap.min.js`。项目 HTML 引用这份本地文件，所有场景共用同一版本。不要修改官方模板；复制到会话工作区后再编辑。缺少 CLI 或本地 GSAP 时报告部署问题，不使用 CDN 或临时安装其他库。

## 请求文件

在视频项目目录创建 `audio_request.json`：

```json
{
  "lang": "zh",
  "voice": "zf_001",
  "speed": 1.0,
  "lines": [
    { "id": "01", "text": "第一段讲解。", "sfx": ["whoosh"] },
    { "id": "02", "text": "第二段讲解。", "sfx": ["pop"] }
  ]
}
```

- `lines[].id` 唯一，仅使用字母、数字、下划线或连字符；至少一行非空旁白。
- `lang` 默认 `zh`，`voice` 默认中文 `zf_001` / 英文 `am_michael`，`speed` 默认 `1.0`。

## 命令

先检查工具（含 `npx` 与 `hyperframes`）、Kokoro 模型与离线音效文件，不执行推理：

```bash
"$SERVER_PYTHON" "$SKILLS_DIR/media-use/scripts/media-preflight.py" --pretty
```

需要先取得旁白实际时长、调整画面和试听时，只生成并装配音频：

```bash
node "$SKILLS_DIR/media-use/scripts/audio-pipeline.mjs" \
  --project "$WORKSPACE/.temp/video/<slug>" --request audio_request.json --starts 0,10.8
```

最终交付运行完整流程（会重新生成音频）：

```bash
node "$SKILLS_DIR/media-use/scripts/video-finalize.mjs" \
  --project "$WORKSPACE/.temp/video/<slug>" --name "video.mp4" --starts 0,10.8
```

`--request`、`--meta` 相对项目目录解析。`--starts` 按旁白顺序指定开始秒数；省略则从 0 连续播放。场景必须容纳实际语音，不能截断旁白。字幕以 `voices[].words` 的句级起止时间加对应场景起点定位，使用 HTML/CSS 与 GSAP 呈现。

## 输出与校验

- `assets/voice/<id>.wav`、`assets/sfx/*.mp3`：项目内音频素材。
- `audio_meta.json`：`voice_id`、`voices`、`sfx`、`total_duration_s`。素材路径相对项目目录；`voices[].words` 记录 Kokoro 的真实句级起止时间，并非逐词对齐。
- `audio-assemble.mjs` 替换 `index.html` 中 `hf-audio:begin/end` 音频块；模板的 `AUDIO_CLIPS` 是插入点。重复装配不会叠加标签。
- 音轨装配后、渲染前运行 `hyperframes check --json`，检查失败不进入渲染。
- `renders/<name>.mp4`：本次明确指定的渲染结果，不按目录修改时间挑选文件。
- `audio-verify.mjs` 检查旁白与音效挂载、成品音轨、全片和各旁白窗口非静音，以及旁白结束时间不超过视频时长，写入 `audio_report.json`。数值校验不能代替试听与字幕同步检查。
- 任一步失败均非零退出；只在校验通过后复制至 `$WORKSPACE/output/<name>.mp4`。最终直接交付该真实存在的 MP4 文件，说明文件名与时长；工程 HTML、预览图、音频素材、`renders/` 中间文件及命令均不作为视频成品交付。

## 显式静音

只有用户要求静音时使用 `video-finalize.mjs --silent`。它清空受管音频块，跳过音频生成，渲染后移除音轨，并校验成品确实无音轨；不需要请求文件或模型。
`audio-pipeline.mjs --silent` 只清空受管音频块，不执行渲染。
