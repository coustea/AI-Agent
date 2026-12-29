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

普通业务按 `api → services → repositories/models` 分层，系统公共基础设施收口在 `core/`，磁盘与文档处理收口在 `storage/`，知识库领域收口在 `rag/`，单主 Agent 引擎独立放在 `agent/`；前端 React 页面承担展示层，后端返回 JSON 或 SSE，不额外创建服务端页面模板。

```text
app/
├── main.py                       应用入口：lifespan、异常映射、中间件与总路由挂载
├── config/                       配置文件读取
│   ├── config.py                 强类型配置加载（config.yaml）
│   └── models.py                 models.json 模型注册表加载与校验（字段全部必填）
├── core/                         系统公共基础能力
│   ├── database.py               异步引擎、UTC 时间列与会话管理
│   ├── cancellation.py           取消屏蔽下的清理与提交等待
│   ├── logger.py                 脱敏日志、链路追踪与标准库接管
│   └── security.py               密码哈希、JWT 签发校验与身份上下文
├── api/                          HTTP / SSE 接入层
│   ├── router.py                 健康探针（/healthz、/readyz）与 /api/v1 根路由聚合
│   ├── deps.py                   共享 FastAPI 依赖（DbSession、CurrentUser、RunServiceDep 等）
│   ├── response.py               统一 {code, message, data} 响应信封
│   ├── middleware/jwt.py         JWT 认证与完整 ASGI 响应日志中间件
│   └── routes/{auth,chat,knowledge,models,profile}.py  HTTP/SSE 路由
├── schemas/{auth,chat,knowledge,models,profile}.py  HTTP 请求与响应模型
├── services/                     业务逻辑与外部协作编排
│   ├── account.py                账号注册、登录与个人资料
│   ├── learner_profile.py        聊天自动生成学习画像、只读记忆投影与后台增量更新
│   ├── chat.py                   会话 CRUD、消息历史、附件与产物访问控制
│   └── runs.py                   唯一运行编排、模型运行时组装与单进程内存实时事件流
├── models.py                     SQLModel 表结构（Mentorly 自有业务表）
├── repositories/
│   └── chat.py                   会话、消息、附件位置投影与查询（事务提交由 Service 负责）
├── rag/                          个人与公共知识库领域包
│   ├── service.py                个人知识库集合、文档与上传管理
│   ├── store.py                  分块、OpenCode Go 嵌入与 Chroma 检索
│   └── ingest.py                 公共语料导入命令
├── storage/                      文件与工作空间层
│   ├── files.py                  上传类型分派、原件存储与文档文本提取
│   ├── documents.py              已提取正文的共享切分、分词与相关片段检索
│   └── workspace.py              路径校验、原子写入、文件锁与产物文件访问
└── agent/                        独立 Agent 引擎
    ├── execution/                单轮执行：contracts.py、errors.py、history.py、middleware.py、stream.py
    ├── llm.py                    模型解析与启动校验（resolve_model/validate_model_config）及 ChatOpenAI 工厂
    ├── token.py                  输入 Token 一次性估算与消息类型构成
    ├── mcp/                      runtime.py（连接与会话）、middleware.py、tools.py
    ├── sandbox.py                虚拟挂载、路径与 Shell 沙箱、进程组生命周期、build_backend
    ├── roles/                    tutor.py（单主 Agent 显式装配 4 层通用中间件与工具）
    ├── tools/                    workspace.py、attachments.py、knowledge_search.py、web_fetch.py、web_search.py、vision.py
    └── prompts/                  loader.py、system.md、profile/extract.md
```

### 显式调用链路

```text
HTTP 入口：main.py → JWTAuthMiddleware → RequestLogMiddleware → api/routes/*
认证：routes/auth.py → services/account.py → models.User + core/security.py
画像：routes/profile.py → services/learner_profile.py → models.LearnerProfile + storage/workspace.py
      成功运行终态 → LearnerProfileUpdater 后台增量抽取 → 更新画像并渲染只读 AGENTS.md（注册与首次读取不初始化）
模型目录：routes/models.py → services/models.py → server/models.json 注册表（models.REGISTRY）并持久化 users.selected_model
运行提交：routes/chat.py:start_run → RunService.start_run → services/{conversation,messages}.py + repositories/runs.py 单事务建单
后台执行：RunService._execute → TutorAgent.create_run（内部解析凭据与目录快照、创建 LLM 并由 agent/execution/history.py 构建历史）→ TutorRun.stream → stream_graph
          → LiveEvent / PersistMessage / RunResult；实时事件 → RunEventBus 内存通道，完成消息 → services/messages.py
          收尾 → RunService._finalize → repositories/runs.py 与 services/messages.py 单一终态事务
事件订阅：/runs/stream → RunService.user_run_events → RunEventBus 用户队列（数据库活动快照）
          /runs/{id}/events → RunService.stream_events → RunEventBus 整数序号通道；通道缺失时按数据库终态补发 end
附件：    routes/chat.py → services/attachments.py → repositories/attachments.py + storage/{files,workspace}.py
          Agent 历史附件 → AgentRunContext.history（已加载消息与附件快照，工具不再查询数据库）
知识库：  routes/knowledge.py → rag/service.py → models.py + rag/store.py + storage/{documents,files,workspace}.py
Agent 检索：agent/tools/knowledge_search.py → rag/store.py
```

`api/` 只负责 HTTP/SSE 传输、共享依赖注入与错误信封；`services/` 负责业务规则、授权、事务边界与外部协作编排；复杂会话、消息、附件与运行查询分别收口在 `repositories/{conversation,messages,attachments,runs}.py`，简单模型查询仍由 Service 直接使用 SQLModel，避免无意义的透传仓储层。知识库领域统一收口在 `rag/`，Agent 仅通过 `rag.store.search` 访问只读检索，不导入 `rag.service` 或数据库层。`services/runs.py` 是运行唯一编排者，通过会话、消息、附件服务与各自仓库在单事务中落库；`services/run_events.py::RunEventBus` 作为注入钩子只做当前进程内存事件转发与用户状态分发，不读写数据库。`TutorAgent.create_run` 通过 `model_catalog()` 解析模型规格、调用 `create_chat_model(spec, ...)` 创建标准 `ChatOpenAI`，并直接接收 `services/messages.py::load_history` 加载的 `MessageHistory`，由 `agent/execution/history.py::build_history` 一次性构建纯字符串 / 标准多模态历史消息；`agent/token.py::estimate_input` 在此一次性估算输入 Token 与消息类型构成；Agent 通过 `stream_graph` 只产出 `LiveEvent`、`PersistMessage` 和 `RunResult`，不导入业务服务、数据库模型或仓储层。

数据库保存消息（`user/assistant/tool`）、附件文件实体、用户模型选择、会话上下文快照与运行 Token 统计；不保存运行时间线、附件分析或断点。消息 `content_blocks` 保持用户输入的原始有序块结构，工具调用参数按 LangChain 规范 `tool_calls` 原样保存。单主 Agent 在 `roles/tutor.py` 显式装配 4 层通用中间件与工具。被替代的旧平铺模块路径已彻底删除，不保留旧路径转发文件。

### 模型接入与 Token 管理

厂商与模型登记在受 Git 跟踪的 `server/models.json`（`app/config/models.py` 启动时解析校验）：每个厂商配置 `base_url`、`api_key` 字面量与 `models` 数组；每个模型必须完整声明 `id`、`upstream_model`、`inputs`（`text`/`image`）、`context_window`、`max_output_tokens`、`output_limit_field`、`stream_usage` 与 `reasoning` 思考档位参数映射。所有字段必填，代码不写默认值也不读取环境变量；模型目录完全来自该配置，不调用 `/v1/models` 动态发现。系统主模型与视觉模型在 `server/config.yaml` 的 `agent.model`、`agent.vision.model` 中声明，启动时校验存在且视觉模型支持 `image`；`config.yaml` 不包含厂商或模型能力定义，`models.json` 不包含默认模型。

| 能力/数据 | 外部上游模型服务 | Mentorly |
|---|---|---|
| 模型注册与目录 | — | `models.json` + `models.REGISTRY`；`services/models.py` 返回目录并持久化 `users.selected_model`；`config.yaml` 的 `agent.model`/`agent.vision.model` 在启动时校验；`inputs` 含 `image` 决定多模态/纯文本构建 |
| 模型请求参数 | 接收标准 Chat Completions 请求并返回标准响应 | `llm.py::create_chat_model(spec, *, streaming, reasoning, run_id)` 按模型声明的厂商连接与思考档位映射构造 `ChatOpenAI`；`ReasoningChatOpenAI` 仅做 `reasoning_content` 读写、纯字符串归一化与当轮限定回传 |
| 输入 Token 估算 | — | `agent/token.py::estimate_input` 在运行开始时一次性估算 system prompt、工具定义与初始历史消息，返回总量与按 `system`/`tools`/`user`/`assistant`/`tool` 的构成（`tiktoken` `o200k_base`，不可用时退字符启发式） |
| 输出 Usage | 响应返回标准 `usage` | `RunExecutionMiddleware` 读取 `usage_metadata`，累计 `output_tokens` / `reasoning_tokens` / `cached_tokens` 写入 `agent_runs`，并发出内部 `usage` 事件与 SSE `context` 事件 |
| 容量检查 | — | `input_budget = context_window - max_output_tokens`；运行开始估算超出预算或响应 usage 超出窗口时以 `context_overflow` 终止，不做逐次重估或历史压缩 |
| 上下文快照 | — | `conversations.context_snapshot` 保存最近一次快照；`GET /conversations/{id}/context` 在模型一致时返回该快照，模型变化时返回当前模型的空估算快照 |

统一数据流：

1. **模型选择**：`GET /api/v1/models` 返回 `models.json` 目录与当前模型（有效的 `users.selected_model` 优先，否则 `config.yaml` 的 `agent.model`）；`POST /api/v1/models/select` 校验后持久化选择。
2. **运行与估算**：`TutorAgent.create_run` 调用 `resolve_model`/`resolve_user_model`、`create_chat_model`、`build_history`，并用 `estimate_input` 一次性估算与预算检查；`RunService` 立即发布 `estimate` 阶段 `context` 事件。
3. **响应与收尾**：中间件读取每次响应 usage 并更新上下文快照与累计用量；`RunService._finalize` 写入 `agent_runs` 终态、Token 统计与 `conversations.context_snapshot`。

知识库从 `config.yaml` 的 `rag.api_key` 读取凭据，直接调用 `rag.base_url` 下的嵌入接口，默认使用 `qwen3-embedding-8b`（4096 维）。公共语料导入方式见[知识库说明](knowledge_base/README.md)。

---

## 1. 为什么必须在启动前装完

Agent 的任务是生成产物，而不是安装环境。技能脚本在缺少依赖或模型时报真实错误，不会现场安装或切换供应商。

| 机制 | 代码位置 | 后果 |
|------|----------|------|
| Shell 最小基础环境 | `app/agent/sandbox.py::build_backend`（`AsyncLocalShellBackend(..., inherit_env=False, env=minimal_shell_env())`） | 仅提供 `PATH`（后端 Python `bin` 置首并注入 Node 全局模块目录）、`HOME`/`TMPDIR`（指向会话工作区及 `.temp/`）与 `LC_*` 等最小非敏感基础环境，不复制完整宿主机环境，不注入密钥 |
| 路径约定 | `app/agent/prompts/loader.py::build_system_prompt` | 文件工具用 `files_*` 虚拟路径，Shell 用工作区真实路径与 `shell_skills`；技能文档已列明预装工具链，Agent 直接执行，仅在真实失败后针对性定位，不预检版本/字体/模块路径 |
| TTS 强制离线 | `.agents/skills/kokoro-tts/scripts/kokoro_tts.py` | 导入 torch 前设置 `HF_HUB_OFFLINE=1`，模型缺失时直接报错并打印下载命令 |
| 技能文档约定 | `.agents/skills/*/SKILL.md` | 明确“安装属于部署工作，生成任务不下载模型或安装依赖” |

> **部署要求**：Agent Shell 的 `PATH` 以项目 Python 环境 `bin` 置首并附带宿主机原始 `PATH` 与 Node 全局模块目录；请以安装时同一用户启动服务并确保工具已预装。技能文档列明依赖后直接执行，Agent 仅在真实执行失败时做一次针对性定位。安装与运行用户不一致、`sudo`/systemd 换用户会造成 `Permission denied`。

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
| 中文字体 | Noto Sans CJK、Arphic UMing（PDF 嵌入） | `brew install --cask font-noto-sans-cjk-sc` | `apt install fonts-noto-cjk fonts-arphic-uming fontconfig` |
| 扫描件 OCR（可选） | `tesseract` + 语言包 | `brew install tesseract tesseract-lang` | `apt install tesseract-ocr tesseract-ocr-chi-sim tesseract-ocr-eng` |
| 特殊图片格式（可选） | `magick` | `brew install imagemagick` | `apt install imagemagick` |

> `misaki` 通过 Python 包 `espeakng-loader` 使用随 wheel 附带的库，`soundfile` 自带 `libsndfile`，因此命令行 `espeak-ng` 不是 TTS 必需项。

### 3.2 Python 依赖

所有后端与 TTS Python 库锁定在 `uv.lock`。项目虚拟环境为 `server/myvenv`（非默认 `.venv`），执行 uv 命令前需设置 `UV_PROJECT_ENVIRONMENT=myvenv`（相对 `server/` 目录）：

```bash
cd "$SERVER_DIR"
export UV_PROJECT_ENVIRONMENT=myvenv
uv sync --locked
# 安装 ppt-master 等锁文件外依赖后，用 --inexact 保留
uv sync --locked --inexact
```

关键组：`deepagents` / `langgraph` / `langchain-*`（Agent）、`torch` / `kokoro` / `misaki[zh]` / `en_core_web_sm` / `soundfile` / `numpy`（TTS）、`PyMuPDF` / `python-docx` / `python-pptx` / `openpyxl` / `Pillow` / `pypdf` / `reportlab` / `pdfplumber` / `markitdown`（文档与图片）。

锁文件外补充（安装脚本自动用 `uv pip install` 装入同一 venv，`--inexact` 保证不被后续同步删除）：`skia-pathops`（ppt-master Shape Boolean）、`uharfbuzz`（文字 operand）、`cairosvg`（SVG→PNG 兼容导出）、`edge-tts`（PPTX 内嵌旁白默认后端）。`playwright` 在锁内，其 Chromium 浏览器由安装脚本执行 `playwright install chromium`（Linux 另跑 `playwright install-deps chromium` 装系统库）。

### 3.3 Node 依赖

| 资源 | 位置 | 来源 |
|------|------|------|
| 仓库根 Node 包 | 仓库根 `node_modules/` | `npm ci`（`docx`、`pptxgenjs`、`react`、`react-dom`、`react-icons`、`sharp` 等，文档技能假定预装） |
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
UV_PROJECT_ENVIRONMENT=myvenv uv run --no-sync hf download hexgrad/Kokoro-82M-v1.1-zh \
  --include "config.json" "kokoro-v1_1-zh.pth" "voices/*.pt" \
  --local-dir models/kokoro
```

必需文件：`config.json`、`kokoro-v1_1-zh.pth`、`voices/*.pt`。脚本固定输出 24 kHz / 16-bit / 单声道 WAV；MP3 用 FFmpeg 转码。文本含英文时需要 `en_core_web_sm`（由 `uv sync` 安装），否则会报真实错误。

### 验证

```bash
cd "$SERVER_DIR"
"$PWD/myvenv/bin/python" .agents/skills/kokoro-tts/scripts/kokoro_tts.py --list-voices
"$PWD/myvenv/bin/python" .agents/skills/kokoro-tts/scripts/kokoro_tts.py \
  --text "测试中文语音合成" --output /tmp/tts-check.wav
```

---

## 5. 视频音轨与成品交付

视频音轨由本地 Kokoro 旁白和随包离线音效组成。`media-use/audio/scripts/audio.mjs` 生成 `audio_meta.json`，`audio-assemble.mjs` 挂载音轨，字幕根据 `voices[].words` 的真实句级起止时间加对应场景起点，用 HTML/CSS 与 GSAP 呈现。

所有工程源码、音频素材、预览与渲染中间结果保留在会话 `.temp/video/<slug>/`。最终通过 `media-use/scripts/video-finalize.mjs` 完成 HyperFrames 渲染与 FFmpeg/ffprobe 验收后，将 MP4 复制到 `output/<name>.mp4`。

用户要求生成视频时，Agent 必须直接交付这个真实存在且通过校验的 MP4 文件；不得停在 HTML、工程目录、预览图、渲染中间文件或本地执行命令。前端自动展示 `output/` 中的成品。

---

## 6. 视频渲染配置

视频技术栈固定为 HyperFrames 渲染、HTML/CSS/SVG 画面、GSAP 动画、Kokoro 配音、同步字幕、离线音效、FFmpeg/ffprobe 校验。Agent 不自行换库；依赖与模型缺失时报告部署问题。

唯一交付入口为 `media-use/scripts/video-finalize.mjs`：生成音频 → 装配音轨 → HyperFrames 检查 → 渲染 → FFmpeg/ffprobe 校验 → 写入 `output/`。复杂视频任务先用 Todo 规划并拆分步骤，主 Agent 负责方案、执行、集成和最终验收。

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
"$PWD/myvenv/bin/python" .agents/skills/media-use/scripts/media-preflight.py --pretty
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

Agent 的 Shell 以 `AsyncLocalShellBackend(inherit_env=False, env=minimal_shell_env())` 启动：仅提供最小非敏感基础环境（项目 Python 环境 `bin` 置于 `PATH` 首位、注入 Node 全局模块目录、`HOME`/`TMPDIR` 指向会话工作区及 `.temp/`、`LC_*` 等），不复制完整 `os.environ`；宿主已有 `FONTCONFIG_FILE` 或标准宿主 `fonts.conf` 路径仅用于工具运行环境兼容，不生成任何字体家族、别名或排版映射。技能文档已列明预装工具链，Agent 直接执行，不预检版本、字体或模块路径；仅在真实命令失败后按错误做一次针对性检查，需要额外依赖时在工作区内安装或创建虚拟环境。

因此：

- 系统包、模型、npm 缓存、浏览器与字体必须安装在**同一服务账户**可读、路径稳定的位置；安装与运行用户保持一致。
- 任务产生的依赖、缓存与配置优先通过工具原生能力放在工作区内；系统临时文件使用独立随机目录。
- macOS 的 `soffice` 不在默认 `PATH`，可由 Agent 探测 `/Applications/LibreOffice.app/Contents/MacOS/soffice` 或调用时显式指定。
- systemd 等部署方式需提供正确的运行用户、工作目录与基础环境（含宿主机 `PATH`）；服务启动时会真实读写探测 `chat_workspace_dir`、`memory_dir`、`personal_kb_dir`、`logs_dir`，失败时记录路径、当前身份、属主与真实 OS 错误，并在核心目录不可用时终止启动。

---

## 9. 基础部署参考

### 9.1 Python 与 Node 依赖

```bash
cd "$SERVER_DIR"
export UV_PROJECT_ENVIRONMENT=myvenv
uv sync --locked
uv sync --locked --inexact
# 锁文件外补充（ppt-master 进阶依赖；失败仅影响对应功能）
uv pip install --python myvenv/bin/python skia-pathops uharfbuzz cairosvg edge-tts
uv run --no-sync playwright install chromium
```

仓库根目录 `npm ci` 安装文档与 pptx 技能运行时（`docx`、`pptxgenjs`、`react-icons`、`sharp` 等）。安装脚本（`script/`）已自动完成以上全部步骤。

服务与技能执行使用 `"$SERVER_PYTHON" -m app.main` 或 `UV_PROJECT_ENVIRONMENT=myvenv uv run --no-sync`，避免默认同步删除后端环境中的锁文件外依赖。

### 9.2 配置与数据库

- 后端只读取仓库中的 `server/config.yaml` 与 `server/models.json`，不读取环境变量，代码不提供默认值，所有字段必须在配置文件中显式声明。
- 必填项：`config.yaml` 的 `database.url`（`mysql+aiomysql://...`）、`jwt.secret_key`、`rag.api_key`、`agent.model`、`agent.vision.model`，以及 `models.json` 中厂商的 `base_url`、`api_key` 与完整模型字段。主模型与视觉模型在启动时校验存在，视觉模型还必须支持图片输入；模型目录与能力完全由 `models.json` 声明，不调用 `/v1/models` 发现。
- 数据库可用 `docker compose up -d mysql` 启动，由 `SQLModel.metadata.create_all` 启动时创建缺失表；结构变更不写迁移脚本，直接删除并重建整个开发数据库。
- 可选 MCP Server 在 `server/config/mcp.json` 中声明；该文件不存在时不加载任何 MCP。

### 9.3 启动服务

```bash
cd "$SERVER_DIR"
export PATH="$SERVER_DIR/myvenv/bin:$PATH"
"$SERVER_PYTHON" -m app.main
```

前端在仓库根目录执行 `npm run dev`（端口 5173），后端端口 9999。健康检查：`/healthz`、`/readyz`；Swagger UI：<http://127.0.0.1:9999/docs>。

### 9.4 API 与测试

统一响应信封：成功 `{"code": 0, "message": "ok", "data": ...}`；失败 `code` 为 HTTP 状态码 × 100。除注册/登录与健康检查外均需 `Authorization: Bearer <JWT>`。

```bash
cd "$SERVER_DIR"
UV_PROJECT_ENVIRONMENT=myvenv uv run --no-sync pytest -q
```

---

## 10. Agent 工作区与路径

文件工具与 Shell 统一使用工作区相对路径：`attachments/` 为只读用户附件目录，`.temp/` 为过程文件，`output/` 为交付产物（工作区其他位置可自由组织中间文件、项目与依赖）；文件工具同时接受以 `/` 开头的工作区虚拟路径，只读技能挂载为 `/skills/`，主 Agent 记忆入口为 `/memory/AGENTS.md`。工作区自动写入 CommonJS `package.json`，原生 `read_file` 工具（`app/agent/tools/workspace.py`）默认读取 500 行（`/skills/**` 自动提升为 1000 行）。`paths.skills`（默认 `server/.agents/skills`）是唯一技能来源目录，由 `build_backend` 整体只读挂载到 `/skills/`；`prompts/loader.py::load_skills_index` 扫描 frontmatter 生成紧凑单行索引拼入单一纯字符串系统提示词。运行开始只加载索引元数据，任务需要时再按 `SKILL.md` 指引读取参考文件或运行技能脚本。主 Agent 始终以只读方式挂载 `/memory/AGENTS.md`（系统由画像自动渲染，可能尚不存在），并拥有 `ls/read_file/write_file/edit_file/delete/glob/grep/execute/write_todos` 完整原生工具与 Shell 执行权限。全部 7 个文件工具均拒绝宿主机绝对路径（如 `/Users/...`、`/home/...`、`/tmp/...`），避免被误拼成工作区内的嵌套目录。

Shell 与 `scope="run"` stdio MCP 由 `SandboxPolicy` 统一驱动跨平台 OS 级内核沙箱（macOS 使用系统内置 `/usr/bin/sandbox-exec`，Linux 使用 `bubblewrap`/`bwrap`）：操作系统运行时环境可只读/执行，写入仅放行当前会话工作区（`attachments/` 只读）与会话短 socket 目录；其他用户与同用户其他会话工作区、其他用户记忆、个人知识库、向量库、日志及服务端源码/配置/数据目录在内核或挂载命名空间层直接不可读不可写。配置项 `agent.execution.sandbox` 默认为 `"required"`，服务启动时自动执行真实沙箱自检，不可用时拒绝启动；特殊受限环境可显式设为 `"disabled"`。

**部署边界**：OS 级文件系统沙箱解决单机多用户文件隔离与防篡改。每轮运行通过 `ProcessTracker` 和独立 POSIX 进程组跟踪自己启动的前台命令：用户取消、命令超时或服务关闭时，先终止本轮拥有的前台进程组并等待回收，再释放会话占用，不扫描也不触碰其他会话进程；原生输出超限会截断。

## 11. 消息、历史压缩与多模态输入

### 请求与持久化链路

```text
POST /conversations/{id}/runs
  api.routes.chat.start_run：解析 action 和有序 content 内容块
  RunService.start_run：校验归属，单事务写用户消息内容块与待执行运行，启动后台任务
  RunService._execute(run_id)：领取运行并通过 services/messages.load_history 按 created_at/id 读取消息行与附件记录
    agent/execution/history.build_history：用稳定 db:{id} 一次性构建历史；仅最新用户轮展开附件正文/图片，历史轮保留引用
  TutorAgent.create_run：内部解析凭据/目录并创建 LLM，直接接收 MessageHistory
    agent.runtime.stream.stream_graph：产出 LiveEvent、PersistMessage、RunResult
  RunService：完成消息立即追加到 messages；_finalize 原子写入运行终态并按需补齐未完成工具回执
  RunEventBus：实时事件只转发；通道缺失时不回写数据库，由服务按数据库终态补发 end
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
  "reasoning": "off"
}
```

重新生成提交 `{"action":"regenerate","reasoning":"off","turn_id":轮次ID}`，续跑提交 `{"action":"resume","reasoning":"off","turn_id":轮次ID}`。`reasoning` 是每轮必填的前端模型档位，只接受 `off`/`low`/`high`/`max`；Mentorly 在 `create_chat_model` 中按模型在 `models.json` 声明的 `reasoning` 档位映射编译请求参数（`reasoning_effort` 走标准参数，其余字段写入 `extra_body`；模型未声明 think 档位时不发送思考参数）。缺失 `reasoning`、旧 `xhigh`/`medium`、旧 `llm_options`、未知字段、客户端预算字段、空 content 隐式重生成、字符串 content 与独立 attachment_ids 数组均被拒绝。

| 数据 | 保存位置 | 用途 |
|---|---|---|
| 对话事实消息 | `Message` (`user/assistant/tool`) | 同时承载历史展示、模型上下文和续跑；`content_blocks` 保存原始有序内容块，按 `created_at/id` 顺序直接还原历史，工具调用与结果成对保留 |
| 轮次与附件 | `ConversationTurn` + `Attachment` | 消息按 `user_id/conversation_id/created_at/id` 排序；附件按 `(user_id, conversation_id, sha256)` 唯一保存文件实体，出现位置由消息内容块引用，上传不创建草稿轮次 |
| 运行状态 | `AgentRun` | 动作、状态、错误、起止时间与 Token 统计（`input_tokens` 输入一次性估算、累计 `output_tokens`/`reasoning_tokens`/`cached_tokens`） |
| 上下文快照 | `Conversation.context_snapshot` | 最近一次上下文占用、预算与输入构成快照（JSON） |
| 实时事件 | 单进程内存通道 | 活跃运行按整数序号续读；结束关闭通道；晚到或重启后由数据库终态补发 end；不承担事实存储 |
| 用户长期画像 | `LearnerProfile` 与 `/memory/AGENTS.md` | 成功对话后由系统异步增量生成结构化画像（含知识图谱），并把只读投影供主 Agent 按需读取；新用户不预置默认画像，不写入当前会话附件目录或分析结论 |

无文字层 PDF 保留原件，模型可按需将页面转为图片。历史图片与文档保留文件入口与引用，主 Agent 可调用 `review`。服务不会将文件路径当作已识别的图片描述；消息接口返回 `turn_id` 与有序 `content_blocks`（图片/文件块内联附件元数据），前端按顺序直接还原图文内容。

### 开发库结构重建

正常启动只执行 `create_all`，只创建缺失表，不自动删除或变更已有表。修改 `server/app/models.py` 后，如开发库已有旧结构（例如新增 `users.selected_model`、`conversations.context_snapshot`、`agent_runs` Token 列），请关闭后端并删除当前 `database.url` 指向的整个开发数据库，再重新启动服务自动建表；仓库不提供迁移脚本或兼容列。旧聊天、附件与凭据数据库记录会随之删除，磁盘上的工作区需自行决定是否保留；`/memory/AGENTS.md` 会在画像更新或下次运行时按当前数据库重新渲染。

### 模型请求经过哪些处理

单主 Agent 在 `roles/tutor.py` 内显式装配精简 4 层通用中间件栈：`ModelCallLimitMiddleware` → `RunExecutionMiddleware`（工具作用域、脱敏进度事件、标准 usage 统计与 `context` 事件、同路径并发写保护与 `finish_reason=length` 截断拦截）→ `ToolErrorMiddleware` → 可选 `MCPToolsMiddleware`。系统提示词由 `prompts/loader.py::build_system_prompt` 装配为单一纯字符串（含精炼 `system.md`、路径契约与紧凑技能索引），工具集包含原生工作区工具（`app/agent/tools/workspace.py`）与业务工具。

`models.json` 顶层的 `timeout_seconds` 交给标准 `ChatOpenAI` 的 HTTP 超时；`max_retries` 直接交给 OpenAI SDK（总尝试数 = 1 + max_retries），由 SDK 对连接/超时、429、408/409 与 5xx 做标准重试并遵守 `Retry-After`；鉴权错误、400、上下文溢出与协议错误不重试。`llm.py` 提供 `resolve_model`/`resolve_user_model`/`validate_model_config` 与 `create_chat_model(spec, *, streaming, reasoning, run_id)`，返回基于 `ChatOpenAI` 的极薄通用适配器 `ReasoningChatOpenAI`（补充 `reasoning_content` 读写、纯字符串归一化与当轮限定回传）。

流式与非流式均由标准 `ChatOpenAI` 执行；错误沿用 OpenAI SDK / LangChain 标准异常类型。`review` 直接使用 `config.yaml` 指定的 `agent.vision.model`（启动时已校验支持图片输入，无回退）；使用非流式 `create_chat_model` 调用并携带本轮 `run_id`。

`stream_graph` 将 LangGraph 流转为实时 `LiveEvent`、待落盘 `PersistMessage` 与唯一 `RunResult` 终态：模型分片按消息 ID 对齐思考/正文，根图 `model`/`tools` 节点新增的 AI/工具消息立即由 `RunService` 落库，运行结束后在单一事务中写入终态。

模型能力与连接由 `server/models.json` 注册表提供；输入 Token 在运行开始时一次性估算（`agent/token.py`），响应 usage 由中间件累计写入 `agent_runs`，会话快照持久化在 `conversations.context_snapshot`；不做历史压缩/摘要，超限以 `context_overflow` 终止。

### 多模态与文档附件

```text
workspace/chat/{user_id}/{conversation_id}/
  attachments/{sha256[:2]}/{sha256}{ext}        原件（内容寻址）
  attachments/{sha256[:2]}/{sha256}{ext}.md     提取全文
  .temp/                                        转换与临时文件
  output/                                       最终产物
```

- 数据库只保存会话内相对路径、文件名、MIME、大小、SHA-256、提取字数和错误。前端上传前用 SHA-256 查重；后端重新计算摘要并按 `(user_id, conversation_id, sha256)` 唯一约束复用同会话附件。图片原件与文档全文不存数据库，也不保存 Base64 正文。
- 上传时不创建轮次、不绑定发送位置；发送请求的 `content` 内容块直接保存到用户消息 `content_blocks`，图片/文件块只引用 `attachment_id`。同一附件可在任意轮重复引用，无需克隆行。
- 提问时不提取或写文件：当前轮的小文档直接加入消息，大文档使用现有 BM25 选择有界片段；历史轮只保留附件引用。`chat.max_extract_chars` 是本轮文档共享的预览字符预算，图片不占文档份额。
- `agent/execution/history.py::build_history` 是唯一消息构建函数：按消息 `role` 直接还原纯字符串 Human/AI/Tool 消息（无随机 `lc_<uuid>`），仅最新轮含图片且 `vision=True` 时使用标准 OpenAI `image_url` 内容块；仅当前活动轮工具调用链附带 `reasoning_content`。所有 LangChain 消息使用稳定 `db:{messages.id}` 作为 ID。
- `PersistMessage` 直接携带 `content_blocks` 与 LangChain 规范 `tool_calls`；失败/取消收尾在 `finalize_run` 中为未完成的工具调用补写占位回执，数据库历史本身保持调用链自洽。
- 多模态模型收到图片块时直接理解；文本模型的图片消息只包含路径与 `review` 指引，Agent 调用 `review` 获取图片内容。原生 `read_file` 遇到图片或二进制文档时直接返回指向 `review` / `read_document` 的提示。`review` 对多模态与文本模型均可用，不设总调用次数，每轮共享 `review` 并发闸门（最多同时 5 个）。
- `review` 只接受当前授权挂载中的虚拟路径或 HTTP/HTTPS 图片地址，直接通过 `resolve_model(run_ctx.cfg.agent.vision.model)` 使用配置的视觉模型，使用 `create_chat_model` 临时客户端发起非流式视觉调用。
- `search_knowledge`、`web_search`、`webfetch` 共享每轮 5 个并发闸门，不限制总调用次数；`academic-document-style` 提供 DOCX/PPTX/XLSX/PDF 编写构造器和 `scripts/check_layout.py`，先覆盖结构/几何校验，需要图片分析或视觉检查时再调用 `review`。
- 需要定位历史附件时用无参 `list_attachments` 按发送顺序列出全部已发送记录（含 `path` 可读路径）。通读提取正文用 `read_document`，每页 8 KiB 并按页头 `next_offset` 逐次续读直至 `null`；局部检索直接用 `grep` / `read_file` 读取 `path`。
