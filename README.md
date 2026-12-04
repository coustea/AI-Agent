# Mentorly · AI 学习辅导平台

Mentorly 是一个通用 AI 学习辅导系统：前端为 React 19 + TypeScript + Vite 单页应用，后端为 FastAPI + SQLModel + MySQL 异步服务。核心是 DeepAgents / LangGraph 驱动的 Tutor、Worker、Explorer 多智能体，支持 Skills、MCP、联网检索、文件与命令操作、视觉审核，并可把 PPT、文档、视频、图表等产物直接写入会话工作区。

> **本文档聚焦 Agent 产物生成所需的外部依赖**：系统库、Python 包、Kokoro TTS 模型、Stable Audio 3 BGM 环境与权重、HyperFrames 视频渲染 CLI 与浏览器。
>
> 所有依赖必须在**启动服务前**由部署者手动安装完成；Agent 在生成任务期间不安装依赖、不下载模型。请先自行安装 Python ≥3.13、uv、Node.js ≥22、git、curl、MySQL，再运行安装脚本。

---

## 目录

- [一键安装脚本](#一键安装脚本)
- [依赖总览](#依赖总览)
- [基础运行时（自行安装）](#基础运行时自行安装)
- [系统级外部库](#系统级外部库)
- [Kokoro TTS 配置与模型](#kokoro-tts-配置与模型)
- [BGM 背景音乐（Stable Audio 3）](#bgm-背景音乐stable-audio-3)
- [视频渲染（HyperFrames）](#视频渲染hyperframes)
- [Python 依赖](#python-依赖)
- [安装后验收](#安装后验收)
- [PATH 与服务环境](#path-与服务环境)
- [常见问题](#常见问题)

---

## 一键安装脚本

仓库根目录 `script/` 下的脚本会在启动前一次性安装所有产物生成依赖（系统库 + Python 包 + Kokoro 模型 + BGM 环境/权重 + HyperFrames CLI + Chromium）：

| 操作系统 | 脚本 | 前置 |
|----------|------|------|
| macOS | [`script/install_system_deps_macos.sh`](script/install_system_deps_macos.sh) | Homebrew、Python ≥3.13、uv、Node.js ≥22、git、curl |
| Debian / Ubuntu | [`script/install_system_deps.sh`](script/install_system_deps.sh) | Python ≥3.13、uv、Node.js ≥22、git、curl、sudo |

```bash
# macOS（仓库根目录执行）
bash script/install_system_deps_macos.sh

# Debian / Ubuntu
sudo bash script/install_system_deps.sh
```

按需开关（两个脚本参数一致）：

```bash
# 只装系统库，不装 Python 依赖/模型/BGM/视频 CLI
bash script/install_system_deps_macos.sh --system-only
sudo bash script/install_system_deps.sh --system-only

# 安装全部可选项（含 OCR、ImageMagick）
bash script/install_system_deps_macos.sh --all
sudo bash script/install_system_deps.sh --all

# 只装运行环境，不下载 Kokoro/BGM 模型权重
bash script/install_system_deps_macos.sh --skip-model-downloads
sudo bash script/install_system_deps.sh --skip-model-downloads
```

> 脚本只会下载模型、同步 uv 环境和安装 npm 包；不会启动服务，也不会修改项目代码。Agent 运行时仍保持离线：TTS 脚本固定 `HF_HUB_OFFLINE=1`，BGM 脚本固定 `uv run --no-sync --offline`。

---

## 依赖总览

| 能力 | 需要的依赖 | 来源 / 安装方式 |
|------|-----------|-----------------|
| 音视频转码与探测 | `ffmpeg`、`ffprobe` | 系统包（brew / apt） |
| Office 转 PDF / XLSX 公式重算 | `soffice`（LibreOffice） | 系统包 |
| PDF 转图 / 文本提取 / 合并 | `pdftoppm`、`pdftotext`、`qpdf` | 系统包（Poppler、qpdf） |
| 文档格式转换 | `pandoc`、`antiword`（Linux）/ `textutil`（macOS） | 系统包 |
| SVG 栅格化 | Cairo 动态库 | 系统包（Cairo / libcairo2） |
| 中文字体 | Noto Sans CJK | 系统字体包 |
| 扫描件 OCR（可选） | `tesseract` + `chi_sim` / `eng` | 系统包（`--ocr`） |
| 特殊图片格式（可选） | ImageMagick `magick` | 系统包（`--extra-images`） |
| 后端 Python 包 | `torch`、`kokoro`、`misaki[zh]`、`soundfile`、`numpy`、`huggingface-hub` 等 | `uv sync --locked --inexact` |
| ppt-master 进阶 Python 包（锁文件外） | `skia-pathops`、`uharfbuzz`、`cairosvg`、`edge-tts` | 脚本用 `uv pip install` 补充；`--inexact` 保证不被同步删除 |
| PPT 视觉评审浏览器 | Playwright Chromium | `playwright install chromium`（Linux 另跑 `playwright install-deps chromium`） |
| PPT 技能 Node 运行时 | `pptxgenjs`、`react`、`react-dom`、`react-icons`、`sharp` | 仓库根 `npm ci` |
| 图表 MCP Server | `@antv/mcp-server-chart@0.9.10` | `npx -y` 预取进 npm 缓存（版本与 `server/config/mcp.json` 一致） |
| Kokoro TTS 模型 | `config.json`、`kokoro-v1_1-zh.pth`、`voices/*.pt` | Hugging Face `hexgrad/Kokoro-82M-v1.1-zh`，脚本下载到 `server/models/kokoro/` |
| BGM 背景音乐 | Stable Audio 3 独立环境 + `small-music` / `medium` 权重 | `server/.tools/stable-audio-3`，权重缓存 `server/models/hf`（Linux 有 ≥12GB NVIDIA 显卡时脚本自动下载 medium） |
| 视频渲染 | HyperFrames CLI + Chromium | `npm install -g hyperframes` 与 `npx hyperframes doctor` |

---

## 基础运行时（自行安装）

脚本**不安装**以下基础运行时，请部署者提前安装：

| 运行时 | 版本 | 用途 |
|--------|------|------|
| Python | ≥ 3.13 | 后端与技能脚本（`server/pyproject.toml` 要求） |
| uv | 最新版 | 后端依赖与 Stable Audio 3 独立环境（<https://docs.astral.sh/uv/>） |
| Node.js / npm / npx | ≥ 22 | HyperFrames CLI 与 MCP Server |
| MySQL | ≥ 8.0 | 业务数据库；`server/docker-compose.yml` 提供 8.4 容器 |
| git / curl | 系统自带 | 下载模型与克隆 Stable Audio 3 |
| Homebrew | 最新版 | macOS 系统包安装 |

---

## 系统级外部库

下表是 Agent 直接调用的系统命令。macOS 使用 Homebrew，Linux 脚本仅支持 Debian/Ubuntu 的 `apt-get`。

| 能力 | 系统命令 | macOS | Debian / Ubuntu |
|------|----------|-------|-----------------|
| 音视频转码 / 校验 | `ffmpeg`、`ffprobe` | `brew install ffmpeg` | `apt install ffmpeg` |
| Office / 公式重算 | `soffice` | `brew install --cask libreoffice` | `apt install libreoffice` |
| PDF 转图 / 文本 | `pdftoppm`、`pdftotext` | `brew install poppler` | `apt install poppler-utils` |
| PDF 合并 / 旋转 | `qpdf` | `brew install qpdf` | `apt install qpdf` |
| 文档转换 | `pandoc` | `brew install pandoc` | `apt install pandoc` |
| 旧 `.doc` 解析 | `textutil` / `antiword` | 系统自带 | `apt install antiword` |
| 压缩包 / HTTP | `zip`、`curl` | 系统自带 | `apt install zip curl` |
| SVG 动态库 | Cairo / libffi | `brew install cairo libffi pkg-config` | `apt install libcairo2 libffi-dev` |
| 中文字体 | Noto Sans CJK | `brew install --cask font-noto-sans-cjk-sc` | `apt install fonts-noto-cjk fontconfig` |
| OCR（可选） | `tesseract` | `brew install tesseract tesseract-lang` | `apt install tesseract-ocr tesseract-ocr-chi-sim tesseract-ocr-eng` |
| 特殊图片（可选） | `magick` | `brew install imagemagick` | `apt install imagemagick` |

> 说明：`misaki` 通过 Python 包 `espeakng-loader` 使用随 wheel 附带的 `libespeak-ng` 与 `espeak-ng-data`，`soundfile` 自带 `libsndfile`，因此命令行 `espeak-ng` 不是 TTS 必需项。

---

## Kokoro TTS 配置与模型

项目唯一语音合成实现是 [`server/.agents/skills/kokoro-tts/scripts/kokoro_tts.py`](server/.agents/skills/kokoro-tts/scripts/kokoro_tts.py)，使用本地 `hexgrad/Kokoro-82M-v1.1-zh` 模型，禁止改用在线 TTS。

### 安装内容

- Python 库：`torch`、`kokoro`、`misaki[zh]`、`en_core_web_sm`、`soundfile`、`numpy`、`huggingface-hub`（由 `uv sync` 安装）。
- 模型目录：`server/models/kokoro/`（不入库）：
  - `config.json`
  - `kokoro-v1_1-zh.pth`（约 327 MB）
  - `voices/*.pt`（音色，默认 `zf_001`）
- 脚本已设置 `HF_HUB_OFFLINE=1` 与 `PYTORCH_ENABLE_MPS_FALLBACK=1`，运行时不会联网。

### 安装命令

安装脚本已自动下载；如需手动执行：

```bash
cd server
uv sync --locked --inexact
mkdir -p models/kokoro
uv run --no-sync hf download hexgrad/Kokoro-82M-v1.1-zh \
  --include "config.json" "kokoro-v1_1-zh.pth" "voices/*.pt" \
  --local-dir models/kokoro
```

### 验证

```bash
cd server
"$PWD/.venv/bin/python" .agents/skills/kokoro-tts/scripts/kokoro_tts.py --list-voices
"$PWD/.venv/bin/python" .agents/skills/kokoro-tts/scripts/kokoro_tts.py \
  --text "今天我们来学习 Worker Pool。" --output /tmp/kokoro-check.wav
```

输出固定为 24 kHz / 16-bit / 单声道 WAV；需要 MP3 时用 FFmpeg 转码。

---

## BGM 背景音乐（Stable Audio 3）

BGM 唯一来源是 Stable Audio 3，独立 uv 环境位于 `server/.tools/stable-audio-3`，避免其 torch 栈污染后端虚拟环境。项目脚本强制 `uv run --no-sync --offline` + `HF_HUB_OFFLINE=1`，不会在运行时安装依赖或下载权重。

### 模型与设备

| 模型 | 设备 | 单次最长 | 选型 |
|------|------|----------|------|
| `small-music` | CPU / Apple Silicon | 120 秒 | 默认；macOS arm64、无 NVIDIA GPU 的机器 |
| `medium` | CUDA | 380 秒 | NVIDIA GPU 显存 ≥ 12 GB |

> 超过单次时长上限时，脚本用 FFmpeg 把短音乐循环并淡入淡出到整片时长。

### 安装命令

安装脚本已自动完成；如需手动执行：

```bash
cd server
mkdir -p .tools models/hf

# 1. 克隆官方项目并建立独立环境
git clone https://github.com/Stability-AI/stable-audio-3.git .tools/stable-audio-3
cd .tools/stable-audio-3
uv sync --inexact
cd ../..

# 2. 下载权重（需先在 Hugging Face 网页接受 Stability AI Community License）
HF_HOME="$PWD/models/hf" uv run --no-sync --project .tools/stable-audio-3 \
  hf download stabilityai/stable-audio-3-small-music

# 3. CUDA 显存 >=12GB 时可额外下载 medium
HF_HOME="$PWD/models/hf" uv run --no-sync --project .tools/stable-audio-3 \
  hf download stabilityai/stable-audio-3-medium
```

权重缓存固定为 `server/models/hf/hub/models--stabilityai--stable-audio-3-*`，部署与运行时必须一致。

### 验证

```bash
cd server
test -f .tools/stable-audio-3/pyproject.toml && echo "Stable Audio 3 环境已就绪"
find models/hf/hub -path '*/models--stabilityai--stable-audio-3-small-music/snapshots/*/model_config.json'
```

若生成失败，脚本会明确报缺失的模型或 CLI，不会切换到兜底曲库或静音。

---

## 视频渲染（HyperFrames）

视频技术栈固定为 HyperFrames 渲染、HTML/CSS/SVG 画面、GSAP 动画、Kokoro 配音、Stable Audio 3 BGM、离线音效、FFmpeg/ffprobe 校验。Agent 不自行换库；依赖与模型缺失时报告部署问题。

项目 `media-use` 技能的唯一交付入口是 `video-finalize.mjs`：生成音频 → 装配音轨 → HyperFrames 检查 → 渲染 → FFmpeg/ffprobe 校验 → 成品写入 `output/`。复杂视频任务先用 Todo 规划，委派有明确文件范围的局部工作，主 Agent 负责集成和最终验收。

### 安装命令

安装脚本已预装；如需手动执行：

```bash
npm install --global hyperframes
npx --yes hyperframes doctor
```

`doctor` 会检查并尽可能安装 Chromium；如输出未通过，按提示修复。硬件编码（`nvenc` / `videotoolbox` / `vaapi` / `qsv`）取决于本机 FFmpeg 构建，不是必需项。

### 验收

```bash
npx --yes hyperframes --version
npx --yes hyperframes doctor --json
```

---

## Python 依赖

后端所有 Python 库锁定在 `server/uv.lock`，不要逐项用系统 `pip` 安装。

```bash
cd server
uv sync --locked
# 安装 Stable Audio 3 等锁文件外依赖后，用 --inexact 保留
uv sync --locked --inexact
```

服务与技能执行使用 `"$SERVER_PYTHON" -m app.main` 或 `uv run --no-sync`，避免 `uv run` 默认同步删除独立环境。关键库：

| 类别 | 主要库 |
|------|--------|
| Agent 运行时 | `deepagents`、`langgraph`、`langchain-core`、`langchain-openai` |
| TTS | `torch`、`kokoro`、`misaki[zh]`、`en_core_web_sm`、`soundfile`、`numpy` |
| 文档 / 图片 | `PyMuPDF`、`python-docx`、`python-pptx`、`openpyxl`、`Pillow`、`CairoSVG`（技能按需） |
| 浏览器自动化 | `playwright` + Chromium（PPT 视觉评审用 Playwright Chromium；HyperFrames 渲染用自带 chrome-headless-shell） |

---

## 安装后验收

先用项目自带探针检查音视频生成能力：

```bash
cd server
"$PWD/.venv/bin/python" .agents/skills/media-use/scripts/media-preflight.py --pretty
```

`ok: true` 表示 ffmpeg / node / uv、Stable Audio 3 与推荐模型、Kokoro 模型、离线音效均齐备。

再检查系统命令：

```bash
for cmd in zip curl ffmpeg ffprobe soffice pdftoppm pdftotext qpdf pandoc; do
  printf '%-12s ' "$cmd"; command -v "$cmd" || echo '缺失'
done
```

macOS 若 `soffice` 缺失：

```bash
export PATH="/Applications/LibreOffice.app/Contents/MacOS:$PATH"
```

基础部署（数据库、配置、启动）见 [server/README.md](server/README.md)。

---

## PATH 与服务环境

Agent 的 Shell 使用 `LocalShellBackend(inherit_env=True)`，原生继承宿主系统环境变量（不在代码中注入自定义 `env=`）；`WORKSPACE`、`SKILLS_DIR`、`SERVER_PYTHON` 等业务变量可根据 `execution_paths` 在同一次命令中按需导出。

因此：

- 所有工具、模型、浏览器、字体必须安装在**同一服务账户**可读的固定位置。
- Agent 根据 `execution_paths.shell_*` 在同一次 `execute` 中查询并设置 `PATH`、`NODE_PATH`、`SERVER_PYTHON` 等变量，变量不会跨调用保留。
- macOS 的 `soffice` 不在默认 `PATH`，需在调用时加入 `/Applications/LibreOffice.app/Contents/MacOS`。

---

## 常见问题

| 现象 | 处理 |
|------|------|
| Kokoro 报“模型文件缺失” | 在 `server/` 执行安装脚本的 Kokoro 下载命令，确认 `models/kokoro/kokoro-v1_1-zh.pth` 存在 |
| 英文 / 混合文本 TTS 报 `en_core_web_sm` 缺失 | 在 `server/` 执行 `uv sync --locked --inexact`，依赖已在 `pyproject.toml` 声明 |
| BGM 报 Stable Audio 3 未安装 | 确认 `server/.tools/stable-audio-3/pyproject.toml` 存在；运行安装脚本 `--no-system` 重跑 BGM 部分 |
| BGM 下载 401 / 许可错误 | 在 Hugging Face 网页登录并接受 `stabilityai/stable-audio-3-*` 的 Stability AI Community License |
| 视频渲染失败 | 运行 `npx hyperframes doctor`；确认 Node ≥22、ffmpeg、Chromium 就绪 |
| `soffice` 找不到（macOS） | 在调用命令中加入 `/Applications/LibreOffice.app/Contents/MacOS` 到 `PATH` |
| OCR 不生效 | 用 `--ocr` 安装 Tesseract 与语言包，并确认 `chi_sim` / `eng` 可用 |
| 字体渲染错乱 | 安装 Noto Sans CJK 并重启服务；PPT/HTML 中字体名必须真实存在 |

---

## 其他说明

- [配置与数据库](server/README.md#92-配置与数据库)：`config.yaml`、MCP 与数据库。
- [启动服务](server/README.md#93-启动服务)：后端与前端启动命令。
- [API 与测试](server/README.md#94-api-与测试)：接口约定与测试命令。
- [Workspace / Filesystem 适配记录](server/WORKSPACE_REFACTOR.md)。

### 架构简述

| 角色 | 职责 |
|------|------|
| Tutor | 理解需求、制定计划、委派任务、集成与最终验收 |
| Worker | 完成边界明确的局部模块：写代码、生成文件、验证 |
| Explorer | 只读检索：本地源码、文档、联网查证与信息归纳 |

产物统一写入会话工作区的 `output/` 目录，前端直接从产物列表接口读取。
