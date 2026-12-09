# Mentorly · AI 学习辅导平台

Mentorly 是一个通用 AI 学习辅导系统：前端为 React 19 + TypeScript + Vite 单页应用，后端为 FastAPI + SQLModel + MySQL 异步服务。核心是 DeepAgents / LangGraph 驱动的 Tutor、Worker、Explorer 多智能体，支持 Skills、MCP、联网检索、文件与命令操作、视觉审核，并可把 PPT、文档、视频、图表等产物直接写入会话工作区。

后端普通业务按 `api → services → repositories/models` 分层，公共基础设施位于 `core/`，文件与工作空间位于 `storage/`，HTTP 数据模型放在 `schemas/`；推理、工具、中间件及上下文处理独立放在 `server/app/agent/`（`runtime/`、`harness/`、`roles/`、`tools/`、`prompts/`）。详细目录和职责见 [后端分层说明](server/README.md#后端分层与-agent-边界)。

> **本文档聚焦 Agent 产物生成所需的外部依赖**：系统库、Python 包、Kokoro TTS 模型、HyperFrames 视频渲染 CLI 与浏览器。
>
> 所有依赖必须在**启动服务前**由部署者手动安装完成；Agent 在生成任务期间不安装依赖、不下载模型。请先自行安装 Python ≥3.13、uv、Node.js ≥22、git、curl、MySQL，再运行安装脚本。

---

## 目录

- [一键安装脚本](#一键安装脚本)
- [依赖总览](#依赖总览)
- [基础运行时（自行安装）](#基础运行时自行安装)
- [系统级外部库](#系统级外部库)
- [Kokoro TTS 配置与模型](#kokoro-tts-配置与模型)
- [视频渲染（HyperFrames）](#视频渲染hyperframes)
- [Python 依赖](#python-依赖)
- [安装后验收](#安装后验收)
- [PATH 与服务环境](#path-与服务环境)
- [常见问题](#常见问题)

---

## 一键安装脚本

在仓库根目录执行统一安装脚本，支持 macOS、Debian/Ubuntu、Fedora：

```bash
bash script/install_system_deps.sh
```

脚本无参数，检查已有依赖并补齐缺项：系统库、后端 Python 包、Kokoro 模型、HyperFrames CLI 与 Chromium。不要用 sudo 启动整个脚本；需要安装系统包时脚本会单独提权。

生成任务直接使用预装 Python 环境；Kokoro 配音设置 `HF_HUB_OFFLINE=1`，不安装依赖或下载权重。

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
| 视频渲染 | HyperFrames CLI + Chromium | `npm install -g hyperframes` 与 `npx hyperframes doctor` |

---

## 基础运行时（自行安装）

脚本**不安装**以下基础运行时，请部署者提前安装：

| 运行时 | 版本 | 用途 |
|--------|------|------|
| Python | ≥ 3.13 | 后端与技能脚本（`server/pyproject.toml` 要求） |
| uv | 最新版 | 后端依赖与部署环境管理（<https://docs.astral.sh/uv/>） |
| Node.js / npm / npx | ≥ 22 | HyperFrames CLI 与 MCP Server |
| MySQL | ≥ 8.0 | 业务数据库；`server/docker-compose.yml` 提供 8.4 容器 |
| git / curl | 系统自带 | 部署脚本与下载 Kokoro 模型 |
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

## 视频渲染（HyperFrames）

视频技术栈固定为 HyperFrames 渲染、HTML/CSS/SVG 画面、GSAP 动画、Kokoro 配音、同步字幕、离线音效、FFmpeg/ffprobe 校验。Agent 不自行换库；依赖与模型缺失时报告部署问题。

项目 `media-use` 技能的唯一交付入口是 `video-finalize.mjs`：生成 Kokoro 配音与离线音效 → 装配音轨 → HyperFrames 检查 → 渲染 → FFmpeg/ffprobe 校验 → 成品写入 `output/`。字幕按 Kokoro 真实句级时间与场景起点同步。用户要求生成视频时，Agent 必须直接交付通过校验且真实存在的 `output/<name>.mp4`；HTML、工程目录、预览帧、渲染中间文件和命令不作为视频成品交付。复杂视频任务先用 Todo 规划，委派有明确文件范围的局部工作，主 Agent 负责集成和最终验收。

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
# 安装 ppt-master 等锁文件外依赖后，用 --inexact 保留
uv sync --locked --inexact
```

服务与技能执行使用 `"$SERVER_PYTHON" -m app.main` 或 `uv run --no-sync`，避免默认同步删除后端环境中的锁文件外依赖。关键库：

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

`ok: true` 表示 ffmpeg / ffprobe / node / npx / hyperframes、Kokoro 模型、离线音效均齐备。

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
| 视频渲染失败 | 运行 `npx hyperframes doctor`；确认 Node ≥22、ffmpeg、Chromium 就绪 |
| `soffice` 找不到（macOS） | 在调用命令中加入 `/Applications/LibreOffice.app/Contents/MacOS` 到 `PATH` |
| OCR 不生效 | 用 `--ocr` 安装 Tesseract 与语言包，并确认 `chi_sim` / `eng` 可用 |
| 字体渲染错乱 | 安装 Noto Sans CJK 并重启服务；PPT/HTML 中字体名必须真实存在 |

---

## 其他说明

- [配置与数据库](server/README.md#92-配置与数据库)：`config.yaml`、MCP 与数据库。
- [启动服务](server/README.md#93-启动服务)：后端与前端启动命令。
- [API 与测试](server/README.md#94-api-与测试)：接口约定与测试命令。

### 架构简述

| 角色 | 职责 |
|------|------|
| Tutor | 理解需求、制定计划、委派任务、集成与最终验收 |
| Worker | 完成边界明确的局部模块：写代码、生成文件、验证 |
| Explorer | 只读检索：本地源码、文档、联网查证与信息归纳 |

产物统一写入会话工作区的 `output/` 目录，前端直接从产物列表接口读取。
