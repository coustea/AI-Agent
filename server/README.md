# Mentorly 后端服务（`server/`）—— 产物生成依赖与部署

本文说明 Agent 生成产物（PPT、DOCX、XLSX、PDF、视频、音频、TTS、BGM）时所需的**全部外部依赖**：系统库、Python 包、Kokoro TTS 模型、Stable Audio 3 BGM 环境与权重、HyperFrames 视频渲染 CLI。所有依赖必须在**启动服务前**由部署者手动安装完成；Agent 在生成任务期间不安装依赖、不下载模型。

基础运行时（Python ≥3.13、uv、Node.js ≥22、MySQL、git、curl）由部署者提前安装，安装脚本只负责校验，不负责安装它们。

---

## 目录

1. [为什么必须在启动前装完](#1-为什么必须在启动前装完)
2. [一键安装脚本](#2-一键安装脚本)
3. [依赖清单](#3-依赖清单)
4. [Kokoro TTS 配置](#4-kokoro-tts-配置)
5. [BGM 背景音乐配置](#5-bgm-背景音乐配置)
6. [视频渲染配置](#6-视频渲染配置)
7. [安装后验收](#7-安装后验收)
8. [PATH 与服务环境](#8-path-与服务环境)
9. [基础部署参考](#9-基础部署参考)
10. [Agent 工作区与路径](#10-agent-工作区与路径)

---

## 1. 为什么必须在启动前装完

Agent 的任务是生成产物，而不是安装环境。技能脚本在缺少依赖或模型时报真实错误，不会现场安装或切换供应商。

| 机制 | 代码位置 | 后果 |
|------|----------|------|
| Shell 原生系统环境 | `app/chat/workspace.py::build_backend`（`LocalShellBackend(..., inherit_env=True)`） | 原生继承宿主机 `PATH`/`HOME` 等系统环境，不从代码注入 `env=`；业务变量按 `execution_paths` 使用或导出 |
| 工具必须能被“查到” | `app/chat/prompt.py::build_execution_paths` | 文件工具用 `files_*` 虚拟路径，Shell 用 `shell_*` 真实路径；Agent 按需设置单次命令的 `PATH` |
| TTS 强制离线 | `.agents/skills/kokoro-tts/scripts/kokoro_tts.py` | 导入 torch 前设置 `HF_HUB_OFFLINE=1`，模型缺失时直接报错并打印下载命令 |
| BGM 强制离线 | `.agents/skills/media-use/audio/scripts/lib/bgm.mjs` | 固定 `uv run --no-sync --offline` + `HF_HUB_OFFLINE=1`，不安装依赖、不下载权重 |
| 技能文档约定 | `.agents/skills/*/SKILL.md` | 明确“安装属于部署工作，生成任务不下载模型或安装依赖” |

> **PATH 的实际影响**：Agent Shell 通过 `inherit_env=True` 继承启动服务进程时的宿主系统环境；请确保部署工具位于服务进程可见的系统 `PATH` 中，并将需要额外加路径的工具（如 macOS `soffice`）在命令中显式加入 `PATH`。

---

## 2. 一键安装脚本

仓库根目录 `script/` 下的两个脚本在启动前一次性装齐所有产物生成依赖：

| 操作系统 | 脚本 | 包管理器 |
|----------|------|----------|
| macOS | [`../script/install_system_deps_macos.sh`](../script/install_system_deps_macos.sh) | Homebrew + uv + npm |
| Debian / Ubuntu | [`../script/install_system_deps.sh`](../script/install_system_deps.sh) | apt + uv + npm |

```bash
# macOS（仓库根目录执行）
bash script/install_system_deps_macos.sh

# Debian / Ubuntu
sudo bash script/install_system_deps.sh
```

按需开关（两个脚本参数一致）：

```bash
# 只装系统库
bash script/install_system_deps_macos.sh --system-only
sudo bash script/install_system_deps.sh --system-only

# 安装全部可选项（OCR、ImageMagick）
bash script/install_system_deps_macos.sh --all
sudo bash script/install_system_deps.sh --all

# 只装运行环境，不下载 Kokoro/BGM 模型权重
bash script/install_system_deps_macos.sh --skip-model-downloads
sudo bash script/install_system_deps.sh --skip-model-downloads
```

脚本会检查 Python/uv/Node/git/curl 是否已安装，缺失时提示用户自行安装；随后安装系统库、`uv sync`、下载 Kokoro 模型、建立 Stable Audio 3 环境并下载权重、安装 HyperFrames CLI 与 Chromium。

---

## 3. 依赖清单

### 3.1 系统级外部库

下表只列 Agent 直接调用的系统命令；运行时由 `uv` / `npm` 管理的包见后文。

| 能力 | 系统命令 | macOS（Homebrew） | Debian / Ubuntu |
|------|----------|-------------------|-----------------|
| 音视频转码与校验 | `ffmpeg`、`ffprobe` | `brew install ffmpeg` | `apt install ffmpeg` |
| Office 转 PDF / 公式重算 | `soffice` | `brew install --cask libreoffice` | `apt install libreoffice` |
| PDF 转图 / 文本提取 | `pdftoppm`、`pdftotext` | `brew install poppler` | `apt install poppler-utils` |
| PDF 合并与旋转 | `qpdf` | `brew install qpdf` | `apt install qpdf` |
| 文档格式转换 | `pandoc` | `brew install pandoc` | `apt install pandoc` |
| 旧 `.doc` 解析 | `textutil` / `antiword` | 系统自带 | `apt install antiword` |
| 压缩包 / HTTP | `zip`、`curl` | 系统自带 | `apt install zip curl` |
| SVG 动态库 | Cairo / libffi | `brew install cairo libffi pkg-config` | `apt install libcairo2 libffi-dev` |
| 中文字体 | Noto Sans CJK | `brew install --cask font-noto-sans-cjk-sc` | `apt install fonts-noto-cjk fontconfig` |
| 扫描件 OCR（可选） | `tesseract` + 语言包 | `brew install tesseract tesseract-lang` | `apt install tesseract-ocr tesseract-ocr-chi-sim tesseract-ocr-eng` |
| 特殊图片格式（可选） | `magick` | `brew install imagemagick` | `apt install imagemagick` |

> `misaki` 通过 Python 包 `espeakng-loader` 使用随 wheel 附带的库，`soundfile` 自带 `libsndfile`，因此命令行 `espeak-ng` 不是 TTS 必需项。

### 3.2 Python 依赖

所有后端与 TTS Python 库锁定在 `uv.lock`：

```bash
cd "$SERVER_DIR"
uv sync --locked
# 安装 Stable Audio 3 等锁文件外依赖后，用 --inexact 保留
uv sync --locked --inexact
```

关键组：`deepagents` / `langgraph` / `langchain-*`（Agent）、`torch` / `kokoro` / `misaki[zh]` / `en_core_web_sm` / `soundfile` / `numpy`（TTS）、`PyMuPDF` / `python-docx` / `python-pptx` / `openpyxl` / `Pillow`（文档与图片）。

锁文件外补充（安装脚本自动用 `uv pip install` 装入同一 venv，`--inexact` 保证不被后续同步删除）：`skia-pathops`（ppt-master Shape Boolean）、`uharfbuzz`（文字 operand）、`cairosvg`（SVG→PNG 兼容导出）、`edge-tts`（PPTX 内嵌旁白默认后端）。`playwright` 在锁内，其 Chromium 浏览器由安装脚本执行 `playwright install chromium`（Linux 另跑 `playwright install-deps chromium` 装系统库）。

### 3.3 Node 依赖

| 资源 | 位置 | 来源 |
|------|------|------|
| 仓库根 Node 包 | 仓库根 `node_modules/` | `npm ci`（`pptxgenjs`、`react`、`react-dom`、`react-icons`、`sharp` 等，pptx 技能假定预装） |
| AntV MCP Server | npm 缓存（npx 复用） | `npx -y @antv/mcp-server-chart@0.9.10` 预取，版本与 `server/config/mcp.json` 一致 |
| HyperFrames CLI | 全局 npm 包 `hyperframes` | npm registry；自带 Chromium |

### 3.4 模型与运行环境

| 资源 | 位置 | 来源 |
|------|------|------|
| Kokoro 模型与音色 | `server/models/kokoro/` | `hexgrad/Kokoro-82M-v1.1-zh` |
| Stable Audio 3 项目 | `server/.tools/stable-audio-3/` | `https://github.com/Stability-AI/stable-audio-3` |
| BGM 模型权重 | `server/models/hf/hub/` | `stabilityai/stable-audio-3-small-music`（默认）、`medium`（CUDA ≥12GB 时脚本自动下载） |
| Playwright Chromium | `~/.cache/ms-playwright/` | `playwright install chromium`（ppt-master 视觉评审用） |

---

## 4. Kokoro TTS 配置

唯一实现：`.agents/skills/kokoro-tts/scripts/kokoro_tts.py`，本地模型 `hexgrad/Kokoro-82M-v1.1-zh`，禁止 Edge-TTS / gTTS / HeyGen / ElevenLabs / Gemini TTS / `npx hyperframes tts` 等方案。

### 安装

安装脚本已自动完成；手动步骤如下：

```bash
cd "$SERVER_DIR"
mkdir -p models/kokoro
uv run --no-sync hf download hexgrad/Kokoro-82M-v1.1-zh \
  --include "config.json" "kokoro-v1_1-zh.pth" "voices/*.pt" \
  --local-dir models/kokoro
```

必需文件：`config.json`、`kokoro-v1_1-zh.pth`、`voices/*.pt`。脚本固定输出 24 kHz / 16-bit / 单声道 WAV；MP3 用 FFmpeg 转码。文本含英文时需要 `en_core_web_sm`（由 `uv sync` 安装），否则会报真实错误。

### 验证

```bash
cd "$SERVER_DIR"
"$PWD/.venv/bin/python" .agents/skills/kokoro-tts/scripts/kokoro_tts.py --list-voices
"$PWD/.venv/bin/python" .agents/skills/kokoro-tts/scripts/kokoro_tts.py \
  --text "测试中文语音合成" --output /tmp/tts-check.wav
```

---

## 5. BGM 背景音乐配置

唯一实现：`.agents/skills/media-use/audio/scripts/lib/bgm.mjs`，通过独立 uv 环境调用 Stable Audio 3 CLI。运行时固定 `uv run --no-sync --offline` 与 `HF_HUB_OFFLINE=1`。

### 安装

安装脚本已自动完成；手动步骤如下：

```bash
cd "$SERVER_DIR"
mkdir -p .tools models/hf
git clone https://github.com/Stability-AI/stable-audio-3.git .tools/stable-audio-3
cd .tools/stable-audio-3 && uv sync --inexact && cd ../..

# 需先在 Hugging Face 接受 Stability AI Community License
HF_HOME="$PWD/models/hf" uv run --no-sync --project .tools/stable-audio-3 \
  hf download stabilityai/stable-audio-3-small-music

# NVIDIA 显存 >=12GB 时可下载 medium
HF_HOME="$PWD/models/hf" uv run --no-sync --project .tools/stable-audio-3 \
  hf download stabilityai/stable-audio-3-medium
```

模型选择由 `bgm.mjs` 自动完成：macOS arm64 或无 NVIDIA GPU 时用 `small-music`（CPU/MPS，单次最长 120 秒），显存 ≥12 GB 的 CUDA 机器用 `medium`（最长 380 秒）。超出时长由 FFmpeg 循环并淡入淡出补足。项目或权重缺失、CLI 失败、无输出音频都会阻止交付，不会静音兜底。

### 验证

```bash
cd "$SERVER_DIR"
test -f .tools/stable-audio-3/pyproject.toml && echo "Stable Audio 3 环境就绪"
find models/hf/hub -path '*/models--stabilityai--stable-audio-3-small-music/snapshots/*/model_config.json'
```

---

## 6. 视频渲染配置

视频技术栈固定为 HyperFrames 渲染、HTML/CSS/SVG 画面、GSAP 动画、Kokoro 配音、Stable Audio 3 BGM、离线音效、FFmpeg/ffprobe 校验。Agent 不自行换库；依赖与模型缺失时报告部署问题。

唯一交付入口为 `media-use/scripts/video-finalize.mjs`：生成音频 → 装配音轨 → HyperFrames 检查 → 渲染 → FFmpeg/ffprobe 校验 → 写入 `output/`。复杂视频任务先用 Todo 规划并委派局部子任务，主 Agent 负责方案、集成和最终验收。

### 安装

安装脚本已预装；手动步骤如下：

```bash
npm install --global hyperframes
npx --yes hyperframes doctor
```

`doctor` 会检查并尽可能安装 Chromium。硬件编码（`nvenc` / `videotoolbox` / `vaapi` / `qsv`）取决于本机 FFmpeg 构建，不是必需项。

### 验证

```bash
npx --yes hyperframes --version
npx --yes hyperframes doctor --json
```

---

## 7. 安装后验收

项目内置能力探针：

```bash
cd "$SERVER_DIR"
"$PWD/.venv/bin/python" .agents/skills/media-use/scripts/media-preflight.py --pretty
```

`ok: true` 表示 ffmpeg / ffprobe / node / npx / hyperframes / uv、Stable Audio 3 与推荐模型、Kokoro 模型、离线音效库齐备。

系统命令复核：

```bash
for cmd in zip curl ffmpeg ffprobe soffice pdftoppm pdftotext qpdf pandoc; do
  printf '%-12s ' "$cmd"; command -v "$cmd" || echo '缺失'
done
```

macOS 若 `soffice` 缺失：

```bash
export PATH="/Applications/LibreOffice.app/Contents/MacOS:$PATH"
```

---

## 8. PATH 与服务环境

Agent 的 Shell 以 `LocalShellBackend(inherit_env=True)` 启动，原生继承宿主机系统环境变量（不在代码中注入自定义 `env=`）。Agent 可直接使用系统 `PATH` 中的工具，业务路径仍依据 `execution_paths`（含 `os`、`arch`、`shell_*`、`project`）在同一次命令中传递或按需导出。

因此：

- 系统包、模型、npm 缓存、浏览器与字体必须安装在**同一服务账户**可读、路径稳定的位置。
- Agent 根据 `execution_paths.shell_*` 和 `project` 查询真实安装位置，在同一次 `execute` 中自行获取系统 `HOME`、`PATH` 并设置 `NODE_PATH`、`SERVER_PYTHON` 等变量；变量不会跨调用保留。
- macOS 的 `soffice` 不在默认 `PATH`，需在调用命令时加入 `/Applications/LibreOffice.app/Contents/MacOS`。

---

## 9. 基础部署参考

### 9.1 Python 与 Node 依赖

```bash
cd "$SERVER_DIR"
uv sync --locked
uv sync --locked --inexact
# 锁文件外补充（ppt-master 进阶依赖；失败仅影响对应功能）
uv pip install skia-pathops uharfbuzz cairosvg edge-tts
uv run --no-sync playwright install chromium
```

仓库根目录 `npm ci` 安装 pptx 技能运行时（`pptxgenjs`、`react-icons`、`sharp` 等）；`npx -y @antv/mcp-server-chart@0.9.10 --help` 预取 MCP 包。安装脚本（`script/`）已自动完成以上全部步骤。

服务与技能执行使用 `"$SERVER_PYTHON" -m app.main` 或 `uv run --no-sync`，避免 `uv run` 默认同步删除锁文件外的 Stable Audio 3 等依赖。

### 9.2 配置与数据库

- 唯一配置源：`server/config.yaml`（gitignore），从 `config.example.yaml` 复制。
- 必填项：`database.url`（`mysql+aiomysql://...`）、`jwt.secret_key`、`agent.llm` 连接字段。
- 数据库可用 `docker compose up -d mysql` 启动，表结构由 `SQLModel.metadata.create_all` 在启动时创建，但不迁移旧表。
- MCP Server 声明在 `server/config/mcp.json`，默认 AntV 图表服务需预取 npm 包。

### 9.3 启动服务

```bash
cd "$SERVER_DIR"
export PATH="$SERVER_DIR/.venv/bin:$PATH"
"$SERVER_PYTHON" -m app.main
```

前端在仓库根目录执行 `npm run dev`（端口 5173），后端端口 9999。健康检查：`/healthz`、`/readyz`；Swagger UI：<http://127.0.0.1:9999/docs>。

### 9.4 API 与测试

统一响应信封：成功 `{"code": 0, "message": "ok", "data": ...}`；失败 `code` 为 HTTP 状态码 × 100。除注册/登录与健康检查外均需 `Authorization: Bearer <JWT>`。

```bash
cd "$SERVER_DIR"
uv run --no-sync pytest -q
```

---

## 10. Agent 工作区与路径

文件工具使用虚拟路径：`/` 为当前会话工作区，`/attachments/` 和 `/skills/` 只读，`/.temp/` 按功能分域存放过程工程与中间素材，`/output/` 仅存放并向前端展示顶层最终产物（禁止在 `/output/` 内建子目录）。只有 Tutor 挂载 `/memory/AGENTS.md`；Worker 与 Explorer 不挂载用户长期记忆。Explorer 仅提供 ls、read_file、glob、grep。

Shell 使用宿主真实路径，以 `workspace/chat/<user_id>/<conversation_id>/` 为初始目录。提示词中的 `execution_paths.files_*` 是文件工具路径，`shell_*` 是 Shell 路径；两者不可混用。Shell 变量必须由 Agent 在同次命令中自行获取或设置并 export。

**部署边界**：LocalShellBackend 不提供操作系统隔离，文件工具权限不限制 Shell。取消异步等待不保证终止宿主命令及其后代；原生输出超限会截断。面向不可信用户前必须提供真实隔离环境。

装配接口、修改文件、测试及限制的详细记录见 [Workspace / Filesystem 适配记录](WORKSPACE_REFACTOR.md)。
