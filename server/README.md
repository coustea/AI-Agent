# Mentorly 后端服务（`server/`）—— 分层、产物生成依赖与部署

本文说明 Agent 生成产物（PPT、DOCX、XLSX、PDF、视频、音频、TTS）时所需的**全部外部依赖**：系统库、Python 包、Kokoro TTS 模型、HyperFrames 视频渲染 CLI。所有依赖必须在**启动服务前**由部署者手动安装完成；Agent 在生成任务期间不安装依赖、不下载模型。

基础运行时（Python ≥3.13、uv、Node.js ≥22、MySQL、git、curl）由部署者提前安装，安装脚本只负责校验，不负责安装它们。

---

## 目录

- [后端分层与 Agent 边界](#后端分层与-agent-边界)
1. [为什么必须在启动前装完](#1-为什么必须在启动前装完)
2. [一键安装脚本](#2-一键安装脚本)
3. [依赖清单](#3-依赖清单)
4. [Kokoro TTS 配置](#4-kokoro-tts-配置)
5. [视频音轨与成品交付](#5-视频音轨与成品交付)
6. [视频渲染配置](#6-视频渲染配置)
7. [安装后验收](#7-安装后验收)
8. [PATH 与服务环境](#8-path-与服务环境)
9. [基础部署参考](#9-基础部署参考)
10. [Agent 工作区与路径](#10-agent-工作区与路径)
11. [消息、历史压缩与多模态输入](#11-消息历史压缩与多模态输入)

---

## 后端分层与 Agent 边界

普通业务按 `api → services → repositories/models` 分层，系统公共基础设施收口在 `core/`，磁盘与文档处理收口在 `storage/`，多智能体引擎独立放在 `agent/`；前端 React 页面承担展示层，后端返回 JSON 或 SSE，不额外创建服务端页面模板。

```text
app/
├── main.py                       应用入口：lifespan、异常映射、中间件与总路由挂载
├── core/                         系统公共基础能力
│   ├── config.py                 强类型配置加载（config.yaml）
│   ├── database.py               异步引擎、UTC 时间列与会话管理
│   ├── logger.py                 脱敏日志、链路追踪与标准库接管
│   └── security.py               密码哈希、JWT 签发校验与身份上下文
├── api/                          HTTP / SSE 接入层
│   ├── router.py                 健康探针（/healthz、/readyz）与 /api/v1 根路由聚合
│   ├── deps.py                   共享 FastAPI 依赖（DbSession、CurrentUser、RunServiceDep 等）
│   ├── response.py               统一 {code, message, data} 响应信封
│   ├── middleware/jwt.py         JWT 认证与完整 ASGI 响应日志中间件
│   └── routes/{auth,chat,profile}.py  认证、画像与聊天 HTTP/SSE 路由
├── schemas/{auth,chat,profile}.py     HTTP 请求与响应模型
├── services/                     业务逻辑层
│   ├── auth.py、profile.py       账号认证与学习者画像同步
│   ├── chat.py                   会话 CRUD、可见历史与产物访问控制
│   ├── runs.py                   显式运行生命周期：start_run() → execute_run(run_id) → 收尾事务
│   ├── attachments.py            附件上传去重、索引化历史附件查询与分析分组持久化
│   └── inputs.py                 按用户顺序组装本轮文字、原图引用与文档片段
├── models.py                     SQLModel 表结构
├── repositories/chat.py          会话、消息、附件位置投影与分析分组查询（事务提交由 Service 负责）
├── storage/                      文件与工作空间层
│   ├── files.py                  上传格式校验、原件存储与文档文本提取
│   ├── documents.py              已提取正文的分块与相关片段检索
│   └── workspace.py              路径校验、原子写入、文件锁与产物文件访问
└── agent/                        独立 Agent 引擎
    ├── runtime/                  backend.py、model.py、stream.py、contracts.py、errors.py
    ├── harness/                  metrics.py、context/{images,messages,tokens}.py、middleware/*
    ├── roles/                    tutor.py、explorer.py、worker.py（各自显式装配中间件与工具）
    ├── tools/                    attachments.py、mcp.py、search.py、vision.py
    └── prompts/                  loader.py、workspace.md、agents/*.md、middleware/*.md
```

调用链：`api/routes/chat.py → services/{chat,attachments,runs}.py → agent/roles/tutor.py → 模型/工具`。`api/` 负责 HTTP/SSE 传输与共享依赖注入；`services/runs.py` 集中承载 `start_run()` → `execute_run(run_id)` 运行生命周期、初始化故障兜底、任务取消、事件落库与收尾事务；`services/attachments.py` 负责上传去重、基于 `message_attachments` 索引的历史附件查询与 `attachment_analyses` / `attachment_analysis_items` 分组持久化；`services/chat.py` 负责会话、可见历史和产物访问控制。Agent 接收准备好的消息、授权目录和按需只读 `find_attachments` / `resolve_attachment` 能力，通过单一 `stream_graph` 输出流返回事件、检查点和唯一终态 `RunOutcome`；不导入 `api`、`schemas`、`services`、`repositories`、`models` 或 `core/database`。

数据库只存图片路径、附件元数据、发送位置索引（`message_attachments`）及分析分组关联（`attachment_analyses`、`attachment_analysis_items`），图片编码发生在 Agent 请求模型之前。各 Agent 仍在各自文件显式装配中间件与工具。被替代的旧平铺模块路径已彻底删除，不保留旧路径转发文件。

---

## 1. 为什么必须在启动前装完

Agent 的任务是生成产物，而不是安装环境。技能脚本在缺少依赖或模型时报真实错误，不会现场安装或切换供应商。

| 机制 | 代码位置 | 后果 |
|------|----------|------|
| Shell 原生系统环境 | `app/agent/runtime/backend.py::build_backend`（`LocalShellBackend(..., inherit_env=True)`） | 原生继承宿主机 `PATH`/`HOME` 等系统环境，不从代码注入 `env=`；业务变量按 `execution_paths` 使用或导出 |
| 工具必须能被“查到” | `app/agent/prompts/loader.py::build_execution_paths` | 文件工具用 `files_*` 虚拟路径，Shell 用 `shell_*` 真实路径；Agent 按需设置单次命令的 `PATH` |
| TTS 强制离线 | `.agents/skills/kokoro-tts/scripts/kokoro_tts.py` | 导入 torch 前设置 `HF_HUB_OFFLINE=1`，模型缺失时直接报错并打印下载命令 |
| 技能文档约定 | `.agents/skills/*/SKILL.md` | 明确“安装属于部署工作，生成任务不下载模型或安装依赖” |

> **PATH 的实际影响**：Agent Shell 通过 `inherit_env=True` 继承启动服务进程时的宿主系统环境；请确保部署工具位于服务进程可见的系统 `PATH` 中，并将需要额外加路径的工具（如 macOS `soffice`）在命令中显式加入 `PATH`。

---

## 2. 一键安装脚本

在仓库根目录运行统一安装脚本，支持 macOS（Homebrew）与 Ubuntu 22.04+（APT）：

```bash
bash script/install_system_deps.sh
```

脚本无参数，检查已有依赖并补齐缺项：系统库、后端 Python 包、Kokoro 模型、HyperFrames CLI 与 Chromium。不要用 sudo 启动整个脚本；安装系统包时脚本会按需提权。

---

## 3. 依赖清单

### 3.1 系统级外部库

下表只列 Agent 直接调用的系统命令；运行时由 `uv` / `npm` 管理的包见后文。

| 能力 | 系统命令 | macOS（Homebrew） | Ubuntu |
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
# 安装 ppt-master 等锁文件外依赖后，用 --inexact 保留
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

## 5. 视频音轨与成品交付

视频音轨由本地 Kokoro 旁白和随包离线音效组成。`media-use/audio/scripts/audio.mjs` 生成 `audio_meta.json`，`audio-assemble.mjs` 挂载音轨，字幕根据 `voices[].words` 的真实句级起止时间加对应场景起点，用 HTML/CSS 与 GSAP 呈现。

所有工程源码、音频素材、预览与渲染中间结果保留在会话 `/.temp/video/<slug>/`。最终通过 `media-use/scripts/video-finalize.mjs` 完成 HyperFrames 渲染与 FFmpeg/ffprobe 验收后，将 MP4 复制到 `output/<name>.mp4`。

用户要求生成视频时，Agent 必须直接交付这个真实存在且通过校验的 MP4 文件；不得停在 HTML、工程目录、预览图、渲染中间文件或本地执行命令。前端自动展示 `output/` 中的成品。

---

## 6. 视频渲染配置

视频技术栈固定为 HyperFrames 渲染、HTML/CSS/SVG 画面、GSAP 动画、Kokoro 配音、同步字幕、离线音效、FFmpeg/ffprobe 校验。Agent 不自行换库；依赖与模型缺失时报告部署问题。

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

`ok: true` 表示 ffmpeg / ffprobe / node / npx / hyperframes、Kokoro 模型、离线音效库齐备。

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

服务与技能执行使用 `"$SERVER_PYTHON" -m app.main` 或 `uv run --no-sync`，避免默认同步删除后端环境中的锁文件外依赖。

### 9.2 配置与数据库

- 后端直接读取仓库中的 `server/config.yaml`。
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

**部署边界**：LocalShellBackend 不提供操作系统隔离，文件工具权限不限制 Shell。每轮运行通过 `ProcessTracker` 和独立 POSIX 进程组跟踪自己启动的前台命令：用户取消、命令超时或服务关闭时，先终止本轮拥有的前台进程组并等待回收，再释放会话占用，不扫描也不触碰其他会话进程；原生输出超限会截断。面向不可信用户前必须提供真实隔离环境。

## 11. 消息、历史压缩与多模态输入

### 请求与持久化链路

```text
POST /conversations/{id}/runs
  api.routes.chat.start_run：解析 action 和有序 content 内容块
  RunService.start_run：校验归属/占用，保存提问与 input_context，创建运行记录，提交后仅传 run_id 启动后台任务
  RunService.execute_run(run_id)：短事务加载运行上下文与已发送附件边界
    services.inputs.build_user_message：文字 + 本轮原图路径 + 文档正文/局部片段
  TutorAgent.stream_run：接收消息、授权目录与只读 find_attachments / resolve_attachment
    各 agent/roles 文件显式装配工具与中间件
    agent.runtime.stream.stream_graph：归并事件、已配对检查点、附件分析与唯一 RunOutcome
  RunService._finalize_run：在收尾事务中原子提交回答、attachment_analyses、快照与运行终态
```

发送示例（允许纯文字、纯图片、纯文件和混合输入，内容按数组顺序处理）：

```json
{
  "action": "send",
  "content": [
    {"type": "text", "text": "解释图片并结合这份文档"},
    {"type": "image", "attachment_id": "已上传图片的 ID"},
    {"type": "file", "attachment_id": "已上传文件的 ID"}
  ],
  "enable_thinking": false
}
```

重新生成只提交 `{"action":"regenerate","enable_thinking":false}`。不再支持空 content 隐式重生成、字符串 content 或独立 attachment_ids 数组。

| 数据 | 保存位置 | 用途 |
|---|---|---|
| 可见问答 | `Message.content` JSON 内容块 | 按用户原始图文顺序保存文字与附件引用、助手正文，不存隐藏模型消息 |
| 附件发送位置投影 | `MessageAttachment` (`message_attachments`) | 与用户消息在同一事务写入的不可变索引投影，按发送顺序、消息位置和附件 ID 定向检索，不扫描全会话消息 |
| 工具过程与输出顺序 | `RunEvent` | SSE 按游标续读；历史接口返回正文与工具事件，前端复用实时事件处理函数 |
| 运行状态及消耗 | `AgentRun` | 明确关联用户消息和回答；usage、请求估值、错误、耗时不混入模型消息 |
| 模型工作上下文 | `Conversation.context_messages` | 原生角色、消息 ID、完整工具配对和摘要；下一轮唯一历史来源；快照计数与落库消息严格一致 |
| 上轮提问前的上下文 | `Conversation.input_context` | 只保留一份重生成快照；失败保留原答案和有效分析，成功原子替换 |
| 附件分析分组与明细 | `AttachmentAnalysis` + `AttachmentAnalysisItem` | 独立保存每次分析分组及关联附件集合，支持同轮多组独立分析、多图对比、文档分析与 Worker 独立结论 |
| 用户长期画像 | `/memory/AGENTS.md` 与画像表 | 仅 Tutor 按需读取，不写入当前会话附件目录或分析结论 |

无文字层 PDF 保留原件，模型可按需将页面转为图片。历史图片与文档保留文件入口及分组分析结论，有视觉工具的角色可调用 `review`。服务不会将文件路径当作已识别的图片描述。历史接口在对应 image/file 内容块中补充 attachment 元数据，前后端一致维护有序多模态内容块。

### 聊天表的开发库重建

当开发库需要应用新表结构（包含 `message_attachments`、`attachment_analyses`、`attachment_analysis_items`）时，关闭后端后在 `server/` 执行：

```bash
uv run python reset_chat.py --apply
```

该命令仅重建当前配置库的 `conversations`、`messages`、`agent_runs`、`run_events`、`attachments`、`message_attachments`、`attachment_analyses`、`attachment_analysis_items`，保留 users、learner_profiles 和磁盘上的工作区/长期记忆。旧聊天和附件数据库记录会删除；已有磁盘文件不自动导入新会话。正常启动只执行 `create_all`，不自动删除或变更已有表。

### 模型请求经过哪些处理

在 macOS 上，每个后台对话任务通过系统自带的 `/usr/bin/caffeinate -i` 临时阻止空闲系统休眠，覆盖附件准备、推理、工具执行、重试和结果保存。屏幕仍可自动熄灭。任务收尾后释放自己的电源断言，后端进程意外退出也会释放。合盖、手动睡眠或关机仍可中断任务。排查长时间停流时，可用 `pmset -g log` 对照休眠、唤醒和模型超时的时间。

各角色中间件在 `agent/roles/tutor.py`、`explorer.py`、`worker.py` 内显式装配。就消息处理而言，顺序是：动态技能提示 → 文件中间件 → 内容能力过滤 → 工具历史清理 → 官方摘要（保护本轮用户图文） → 估算定稿文本、临时编码本轮选中图片 → 回复校验 → 模型客户端协议转换。Explorer 不装技能发现和写入工具。

`agent.llm.timeout` 同时控制 HTTP 各阶段和相邻流式数据块的等待上限，默认 300 秒；只要持续收到数据，生成总时长可以超过该值。SSE 心跳不算模型数据块，连续停流达到上限时关闭本次请求。SDK 异常直接沿用 LangChain 的分类，模型层统一负责重试、分片计时器的超时分类与协议完整性校验；日志记录已接收分片数、是否收到结束帧、重试次数及底层错误链。

流式响应以合法 `finish_reason` 和完整工具参数作为完成边界。结束帧和用量帧到齐后主动关闭流，不再等待 HTTP 响应体排空。响应头返回前以及响应头已返回但尚未产出任何思考、正文、工具参数、usage 或结束帧时的连接中断、超时、限流与 5xx 会由模型层自动重放；一旦产出有效分片，断流由流完整性校验明确报错并保留断点，残缺工具参数不执行，正文与思考按失败事件撤回。结束帧之后仅收尾连接失败时保留完整响应并记录警告，未收到的用量保持未知，不伪造统计。输出长度截断、工具参数残缺、鉴权失败仍明确报错。

主、子 Agent、摘要与视觉审核共用同一个 `ReasoningChatOpenAI` 重试策略，重试次数只在 `agent.llm.max_retries` 配置一次（总尝试数 = 1 + max_retries，0 表示关闭）；SDK 自带重试强制关闭，避免重复计数。模型层统一采用约 0.5→8 秒指数退避与向下抖动，并遵守 429/5xx 的 `Retry-After`（单次等待上限 30 秒）；连接中断、超时、限流、408/409 与 5xx 可重试，鉴权、400、上下文溢出与协议错误不重试。流式首包前重放不会向用户展示重复正文；已产出有效分片后的断流保留已提交有效上下文及工作区文件，供续轮或“继续执行”恢复，已完成文件操作不重放。非流式调用（如视觉审核）传输失败自动重试。修改配置或提示词后重启后端生效。

1. **单次大工具结果转存**由 DeepAgents `FilesystemMiddleware` 负责，将适用工具的长输出保存到会话 `large_tool_results/`，返回文件路径和预览。`ls/glob/grep/read_file/edit_file/write_file/delete` 不经过这条通用转存路径，另有原生结果限制、分页等处理。
2. **旧工具清理**由 `ToolHistoryMiddleware` 按完整请求的文本估值触发。达到阈值后，从旧到新处理可清理的工具结果，保留最近 `tool_results_keep` 条。正文变成 `[cleared]`、artifact 清空；工具名、调用 ID、调用/返回配对、状态以及短参数仍保留。没有按工具名称豁免，`read_file` 的旧结果也可清理。
3. 旧工具清理按预算替换有效工作上下文中的工具结果与长参数；定稿输入层将替换提交到 Graph 并随快照保存，下一轮复用清理结果。用户可见历史由 Message 与 RunEvent 保存。
4. **滚动摘要**沿用 DeepAgents 的分区、工具配对、归档和溢出恢复。被摘要前缀归档到 `conversation_history/<session_id>.md`，有效请求变成“摘要 HumanMessage + 保留的最近历史”。摘要消息带 `lc_source=summarization`；摘要模型固定关闭思考，使用同一轮模型客户端并由模型层统一重试策略处理传输层故障。
5. 框架把 `cutoff_index`、`cutoff_message_id`、`summary_message` 等记录到 `_summarization_event`。`stream_graph` 直接调用官方事件投影函数获得有效快照，不自行猜测摘要覆盖了多少消息。原始 Graph 状态仍保留，跨轮只存投影后的消息；下一轮恢复的列表已含摘要，无需再次加载事件并重复追加摘要。
6. `stream_graph` 消费工具开始事件记录调用，按调用 ID 用 Tutor 校验通过的回复对齐流式正文。完整回复事件只在图内传递。仅在根图消息通过工具配对校验后更新工作快照；工具批次完整归并后才发 `checkpoint`。Service 最多每两秒保存一次中间检查点，最终回答与最终快照一起提交。子代理状态不会写进 Tutor 的上下文；Tutor 只收到 `task` 的返回，子代理的工具进度进入运行事件，供界面回放。

摘要归档发生在工具历史清理之后，因此归档里可能已经是 `[cleared]`；它不是完整展示轨迹的替代品。归档失败时官方仍可能继续摘要，摘要中的历史文件指针会相应缺失。项目不会宣称此时原文已经成功归档。

### `agent.context` 参数

```text
input_budget = int(context_window × 0.95) - agent.llm.max_output_tokens
```

该预算在 Tutor、Explorer、Worker 中共用（内置 5% 协议封装与离线估算安全余量）；计数包括动态系统提示词、实际披露的工具 Schema 和有效历史。Token 是本地保守估算：文本按中英文混合估算，图片块按固定 1024 Token 计入，不读取图片内容；纯文本模型过滤图片后不计视觉成本，Base64 正文始终不按文本统计。每条消息的正文成本随内部上下文快照保存，媒体增删或折叠为引用时失效缓存。供应商实际消耗单独读取响应 usage；请求估值另外保存在运行记录的 `usage.request_estimate`，二者保持独立。

文本估算在 `app/agent/harness/context/tokens.py`，观测事件在 `app/agent/harness/metrics.py`；序列化不计数。消息修改统一通过 `replace_message` 使对应成本失效。摘要、工具历史裁剪与运行追踪共用同一能力感知估值入口；裁剪结果通过中间件 `Command` 回写到 Graph 并随有效上下文保存。

`estimate_image_tokens()` 固定返回 1024，是工程保守估值而非供应商精确值或硬上限；不访问图片路径、URL 或 Base64。

| 参数 | 语义 |
|---|---|
| `context_window` | 模型单次请求的总窗口，需要同时容纳输入与最大输出 |
| `summary_trigger_ratio` | 完整有效请求达到 `input_budget × 比例` 时启动压缩：先一次性清理除最近 `tool_results_keep` 条外的旧工具结果；若仍达到阈值则触发滚动摘要（自动保留 `summary_trigger_ratio × 0.5` 的可用近期历史）；硬预算溢出也可触发官方恢复 |
| `tool_results_keep` | 工具历史清理时保留的最近工具返回条数，不是对话轮数 |
| `image_history_keep` | 跨轮快照额外保留的最近历史用户图片张数；当前真实用户提问图片优先保留，工具历史图片转文件引用 |

单条工具输出自动落盘阈值（4096 Token，约 16KB 文本）、5% 协议安全缓冲与摘要保留系数（触发比例的 50%）均为内部工程不变量，不暴露到用户配置。例如总窗口 204800、最大输出 32768 时，输入预算为 161792，触发比例 0.80 对应约 129433（摘要自动保留约 40% 可用近期历史）。固定提示词和工具定义本身超过预算时，摘要无法解决，直接报错；不会删除用户当前问题来伪装成功。

### 多模态与文档附件

```text
workspace/chat/{user_id}/{conversation_id}/
  attachments/{attachment_id}.{ext}       原件
  attachments/{attachment_id}.extracted.md  提取全文
  .temp/                                  转换与生成的临时文件
  output/                                 最终产物
  conversation_history/                   框架摘要归档
```

- 数据库只保存会话内相对路径、文件名、MIME、大小、SHA-256、提取字数和错误。图片原件、文档全文不存数据库；所有快照均不保存 Base64。
- 上传时校验并原子保存原件，文档同时提取全文到 `.extracted.md`；DOC 外部转换的临时文件也在当前会话 `.temp/`。提取失败保留原件，并在上传响应中返回 extract_error。
- 提问时不再提取或写文件：小文档直接加入消息，大文档使用现有 BM25 选择有界片段。`chat.max_extract_chars` 是本轮文档共享的预览字符预算，图片不占文档份额。
- 内部模型消息使用规范 LangChain 内容块：每张用户图片前附带稳定附件说明文本（`attachment_id`、文件名与虚拟原件路径），图片块携带 `deepagents_blob` 等 Blob 引用元数据，文档块显式标注 `content_state`（`full`/`excerpt`/`reference`/`unavailable`）。Harness 在进入 Agent Graph 前把图片持久化到对话工作区 `/blobs/<sha256>`，框架 `FilesystemMiddleware(offload_binary_content=True)` 在模型请求前自动恢复为标准多模态图片输入；初始与后续检查点、MySQL/Redis 快照均不含 Base64。`agent.llm.image_inputs` 支持 `true`/`false`/`auto`（显式配置优先，`auto` 读取 LangChain 模型画像，未知按纯文本）；框架原生 `UnsupportedContentMiddleware` 按最终 `model.profile` 过滤本次请求。快照保持模型无关：当前真实用户图片与最近 `image_history_keep` 张历史用户图片保留可恢复引用，更早图片与工具生成图片折叠为附件引用，重复快照幂等。
- 无论首轮还是多轮，触发滚动摘要时都完整保护当前轮用户消息的图文顺序与工具配对；首轮长工具链可分段压缩旧工具调用对，尾部超大工具输出走官方卸载，本轮文档正文超预算时先收敛为全文引用，仍超限则明确报错。工具返回的内联媒体先保存到 `.temp/tool-media/`，原生读图直接引用原件，不生成重复 blob。
- 主模型为原生多模态时，用户图文按原始顺序直接发送给主模型；纯文本模型自动过滤图片块，仅保留文字与附件引用并按需调用 `review`。`review` 工具与 `agent.vision` 配置始终保留，不受主模型能力影响；系统不探测图片能力、不按模型名称猜测、也不自动切换主模型。
- `review` 只接受当前角色挂载中的虚拟路径或 HTTP/HTTPS 图片地址，调用成功且定位到本会话已发送附件时自动回传独立分析；Tutor 与 Worker 对图片或文档的直接分析通过统一的末尾结构化标注 `<attachment_analyses>` 回传（由 `ModelResponseMiddleware` 校验本轮读取记录、剥离标注后随回答在同一收尾事务落库），不增加额外模型轮次。
- 摘要固定关闭思考，不依赖摘要记忆附件列表或最近数量上限；跨多次摘要和服务重启后，通过 `find_attachments` 与 `search_document` 按发送顺序和索引精准定位原件、历史分析分组及文档章节。
