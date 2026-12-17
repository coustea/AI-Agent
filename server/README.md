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
│   ├── async_utils.py            取消屏蔽下的清理与提交等待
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
│   ├── usage.py                  ModelGate RunUsage 单条/批量查询与失败降级
│   ├── run_stream.py             Redis 实时事件、时间线归约、检查点与 done 事件
│   ├── attachments.py            附件上传去重、索引化历史附件查询与分析分组持久化
│   └── inputs.py                 按用户顺序组装本轮文字、原图引用与文档片段
├── models.py                     SQLModel 表结构
├── repositories/chat.py          会话、消息、附件位置投影与分析分组查询（事务提交由 Service 负责）
├── storage/                      文件与工作空间层
│   ├── files.py                  上传格式校验、原件存储与文档文本提取
│   ├── documents.py              已提取正文的分块与相关片段检索
│   └── workspace.py              路径校验、原子写入、文件锁与产物文件访问
└── agent/                        独立 Agent 引擎
    ├── runtime/                  backend.py、model.py、model_gate.py、stream.py、contracts.py、errors.py
    ├── harness/                  metrics.py、context/{images,input,messages}.py、middleware/*
    ├── roles/                    tutor.py、explorer.py、worker.py（各自显式装配中间件与工具）
    ├── tools/                    attachments.py、mcp.py、search.py、vision.py
    └── prompts/                  loader.py、workspace.md、agents/*.md、middleware/*.md
```

调用链：`api/routes/chat.py → services/{chat,attachments,runs}.py → agent/roles/tutor.py → 模型/工具`。`api/` 负责 HTTP/SSE 传输与共享依赖注入；`services/runs.py` 集中承载 `start_run()` → `execute_run(run_id)` 运行生命周期、初始化故障兜底、任务取消、事件落库与收尾事务；`services/attachments.py` 负责上传去重、基于 `message_attachments` 索引的历史附件查询与 `attachment_analyses` / `attachment_analysis_items` 分组持久化；`services/chat.py` 负责会话、可见历史和产物访问控制。Agent 接收准备好的消息、授权目录和按需只读 `find_attachments` / `resolve_attachment` 能力，通过单一 `stream_graph` 输出流返回事件、检查点和唯一终态 `RunOutcome`；不导入 `api`、`schemas`、`services`、`repositories`、`models` 或 `core/database`。

数据库只存图片路径、附件元数据、发送位置索引（`message_attachments`）及分析分组关联（`attachment_analyses`、`attachment_analysis_items`），图片编码发生在 Agent 请求模型之前。各 Agent 仍在各自文件显式装配中间件与工具。被替代的旧平铺模块路径已彻底删除，不保留旧路径转发文件。

### ModelGate 边界、上下文快照与 Usage 口径

| 能力/数据 | ModelGate（唯一所有者） | Mentorly |
|---|---|---|
| 模型规格、输入预算公式 | 提供 `/v1/models/spec`（含 `input_budget`） | 只调用并读取 `spec.input_budget` |
| Tokenizer、上下文逐条计量 | 提供 `/v1/tokenize` | 只用于裁剪/摘要决策与上下文快照 |
| 供应商协议差异、thinking、输出上限 | 统一处理 | 不接触供应商协议 |
| Usage 归一化、持久化与按 Run 聚合 | `usage_records` 唯一数据源 | 只按 `run_id` 查询、展示与转发 |
| 消息序列化、裁剪、摘要、Checkpoint | 不负责 | 负责（完整保留上下文管理能力） |
| UI 上下文分类映射与 SSE 事件转发 | 不负责 | 负责（只做展示映射，不本地累计） |

统一数据流：

1. **上下文准备**：Mentorly 序列化 LangChain 消息与工具（官方摘要消息带 `category: "summary"`）→ `POST /v1/tokenize` 获取总 Token、逐条 `message_tokens`、六桶 `breakdown` 与 `input_budget` → 据此裁剪/摘要并保存 `Conversation.context_tokens/context_breakdown` 与断点。该快照是“网关计量快照”，**不是调用 Usage**；Tokenize/spec 失败硬失败，无本地估算回退。
2. **模型调用**：每个物理 `/v1/chat/completions` 请求携带真实 HTTP Header `X-Run-ID`（`ACTIVE_RUN_ID`）与唯一 `X-Call-ID`；模型层每次重试重新生成 `X-Call-ID`，SDK 与 httpx 不隐藏重试。ModelGate 回显响应头 `X-Run-ID`/`X-Call-ID`，Mentorly 校验一致性并把物理 `call_id` 透传到响应元数据/异常，供 trace/summary/vision Usage 事件关联（不写入标准 OpenAI usage JSON）。
3. **Usage 获取**：模型响应中的 `usage`/`usage_source` 不被 Mentorly 解析。每次物理模型调用结束（含失败）后，trace/summary/vision 只发出 `{type:"usage", agent, call_id}` 通知；后端按 `run_id` 调用 `GET /v1/usage/runs/:run`，成功时只转发 `{agent, call_id, usage}`（`RunUsage` 聚合），网关无记录时跳过该事件；`done` 收尾查询一次最终聚合，冷回放按 `run_id` 查询。`RunResp.usage` 为 Run 累计；`MessageResp.usage` 与所属 Run 累计一致，仅填充 `message.id == run.assistant_message_id` 的唯一最终助手消息（一个 Run 只展示一次，用户/中间消息不带）。历史列表按 `run_id` 批量走 `POST /v1/usage/query`，超过 100 个自动分批。
4. **失败策略**：Tokenize/spec 失败硬失败终止本轮；Usage 实时/历史读取失败省略或置空并告警，不阻断模型响应与历史消息；Usage 写库失败由 ModelGate 负责，`pending_calls`/`unknown_calls`/`complete` 如实反映完整性。

ModelGate 端点（Mentorly 只作为客户端）：

- `GET /v1/models`：ModelGate 返回的模型、厂商与能力目录，供前端模型切换。
- `GET /v1/models/spec?model=`：模型规格与 `input_budget`。
- `POST /v1/tokenize`：上下文计量（含 `input_budget`、逐条 `message_tokens` 与六桶 `breakdown`；请求消息可带 `category: "summary"`，其他取值返回 400）。
- `POST /v1/chat/completions`：真实请求头 `X-Run-ID`、`X-Call-ID`；响应回显并标准化 Usage（`usage.prompt_tokens_details.cached_tokens`）。
- 前端模型切换：`GET /api/v1/models` 代理 ModelGate 模型目录；`POST /api/v1/models/select` 切换后续运行的进程当前模型（有活动运行时 409）。
- `GET /v1/usage/runs/:run`：单 Run 实时累计。
- `POST /v1/usage/query`：`{"run_ids":[...]}` 批量查询，原始去重前 ≤100；响应 `{"runs":{run_id:RunUsage}}`，RunUsage 含 `model_calls/pending_calls/unknown_calls/input|output|total_tokens/cached_tokens/complete/usage_source`。

可选知识库向量化（`app/storage/embeddings.py`）默认未配置，启用时直连外部 OpenAI 兼容 `/embeddings`，**不属于**聊天 Run Usage，也不经过 ModelGate；未配置时自动降级为纯 FTS5 检索。

---

## 1. 为什么必须在启动前装完

Agent 的任务是生成产物，而不是安装环境。技能脚本在缺少依赖或模型时报真实错误，不会现场安装或切换供应商。

| 机制 | 代码位置 | 后果 |
|------|----------|------|
| Shell 最小基础环境 | `app/agent/runtime/backend.py::build_backend`（`AsyncLocalShellBackend(..., inherit_env=False, env=minimal_shell_env())`） | 仅提供 `PATH`（宿主机原值）/`HOME`/`TMPDIR`/`LC_*` 等最小非敏感基础环境，不复制完整宿主机环境，不注入/修改 `PATH` |
| 路径约定 | `app/agent/prompts/loader.py::build_workspace_prompt` | 文件工具用 `files_*` 虚拟路径，Shell 用工作区真实路径与 `shell_skills`；Agent 按需自主探测解释器与软件 |
| TTS 强制离线 | `.agents/skills/kokoro-tts/scripts/kokoro_tts.py` | 导入 torch 前设置 `HF_HUB_OFFLINE=1`，模型缺失时直接报错并打印下载命令 |
| 技能文档约定 | `.agents/skills/*/SKILL.md` | 明确“安装属于部署工作，生成任务不下载模型或安装依赖” |

> **部署要求**：Agent Shell 的 `PATH` 为启动服务进程时的宿主机原始 `PATH`（运行时不会修改或追加）；请以安装时同一用户启动服务并确保工具位于该 `PATH` 中，需要时由 Agent 显式探测或使用明确的可执行文件路径。安装与运行用户不一致、`sudo`/systemd 换用户会造成 `Permission denied`。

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

Agent 的 Shell 以 `AsyncLocalShellBackend(inherit_env=False, env=minimal_shell_env())` 启动：仅提供最小非敏感基础环境（宿主机原始 `PATH`、`HOME`、`TMPDIR`、`LC_*` 等），不复制完整 `os.environ`，不在代码中修改或追加 `PATH`。Agent 通过现有 Shell 按需探测 `command -v python3/node/gcc/soffice/ffmpeg`、`uname -s/-m` 等并在工作区内安装依赖或创建虚拟环境。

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
- 数据库可用 `docker compose up -d mysql` 启动，表结构由 `SQLModel.metadata.create_all` 在启动时创建，但**不会修改已有表**；结构变更（例如移除 `agent_runs.usage` 与 `messages.tokens`）不写迁移脚本，直接删除并重建整个开发数据库（`uv run python reset_chat.py --apply` 仅重置聊天表，不会重建 ModelGate 表）。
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

文件工具使用虚拟路径：`/` 为当前会话工作区，`/attachments/` 和 `/skills/` 只读业务资源，`/.temp/` 可存放过程文件，`/output/` 用于向前端展示顶层最终产物（工作区其他位置可自由组织中间文件、项目与依赖）。只有 Tutor 挂载 `/memory/AGENTS.md`；Worker 与 Explorer 不挂载用户长期记忆。三个角色统一拥有 ls、read_file、write_file、edit_file、delete、glob、grep、execute。

Shell 使用宿主机真实路径，以 `workspace/chat/<user_id>/<conversation_id>/` 为初始目录；工作区内拥有完整读写执行权限。所有文件工具与 Shell 显式路径共享统一的真实路径归属校验（覆盖路径穿越、符号链接逃逸与不可信硬链接）。公共权限规则与越权拒绝规则统一写入 `workspace.md` 并由三角色共同加载；Shell 护栏仅拦截明确越权路径与少量宿主机高危操作（提权、关机、磁盘/挂载/内核/防火墙/系统服务等），默认放行工作区内正常命令。错误应区分 `Permission denied`、`Command not found`、文件不存在、应用层拒绝、依赖缺失、超时与环境配置异常。

**部署边界**：当前方案是应用层工作区约束与常见误操作防护，不提供操作系统级隔离，无法防御任意恶意程序读取宿主机文件，配置文件/密钥等仍需在部署层面保护；面向不可信的多租户提供任意代码执行前必须引入真实隔离环境。每轮运行通过 `ProcessTracker` 和独立 POSIX 进程组跟踪自己启动的前台命令：用户取消、命令超时或服务关闭时，先终止本轮拥有的前台进程组并等待回收，再释放会话占用，不扫描也不触碰其他会话进程；原生输出超限会截断。启动自检仅检查核心目录，不探测 Agent 软件依赖。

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
| 工具过程与输出顺序 | `AgentRun.timeline` + Redis 事件流 | SSE 按游标续读，热流过期后从持久时间线冷回放；历史接口返回正文与工具事件，前端复用实时事件处理函数 |
| 运行状态与指标 | `AgentRun` | 明确关联用户消息和回答；错误、耗时、并发峰值与时间线；Usage 不落地本地，按 `run_id` 从 ModelGate 查询 |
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

该命令仅重建当前配置库的 `conversations`、`messages`、`agent_runs`、`attachments`、`message_attachments`、`attachment_analyses`、`attachment_analysis_items`，保留 users、learner_profiles 和磁盘上的工作区/长期记忆。旧聊天和附件数据库记录会删除；已有磁盘文件不自动导入新会话。正常启动只执行 `create_all`，不自动删除或变更已有表；移除 `agent_runs.usage` 与 `messages.tokens` 后请直接删除旧库重建表，不编写迁移或兼容列。

### 模型请求经过哪些处理

在 macOS 上，每个后台对话任务通过系统自带的 `/usr/bin/caffeinate -i` 临时阻止空闲系统休眠，覆盖附件准备、推理、工具执行、重试和结果保存。屏幕仍可自动熄灭。任务收尾后释放自己的电源断言，后端进程意外退出也会释放。合盖、手动睡眠或关机仍可中断任务。排查长时间停流时，可用 `pmset -g log` 对照休眠、唤醒和模型超时的时间。

各角色中间件在 `agent/roles/tutor.py`、`explorer.py`、`worker.py` 内显式装配。就消息处理而言，顺序是：动态技能提示 → 文件中间件 → 内容能力过滤 → 工具历史清理 → 官方摘要（保护本轮用户图文） → 网关计量定稿输入、临时编码本轮选中图片 → 回复校验 → 模型客户端协议转换。三个角色统一装配技能、文件工具、Shell、护栏与文件锁中间件。

`agent.llm.timeout` 同时控制 HTTP 各阶段和相邻流式数据块的等待上限，默认 300 秒；只要持续收到数据，生成总时长可以超过该值。SSE 心跳不算模型数据块，连续停流达到上限时关闭本次请求。SDK 异常直接沿用 LangChain 的分类，模型层统一负责重试、分片计时器的超时分类与协议完整性校验；日志记录已接收分片数、是否收到结束帧、重试次数及底层错误链。

流式响应以合法 `finish_reason` 和完整工具参数作为完成边界。结束帧和用量帧到齐后主动关闭流，不再等待 HTTP 响应体排空。响应头返回前以及响应头已返回但尚未产出任何思考、正文、工具参数、usage 或结束帧时的连接中断、超时、限流与 5xx 会由模型层自动重放；一旦产出有效分片，断流由流完整性校验明确报错并保留断点，残缺工具参数不执行，正文与思考按失败事件撤回。结束帧之后仅收尾连接失败时保留完整响应并记录警告，未收到的用量保持未知，不伪造统计。输出长度截断、工具参数残缺、鉴权失败仍明确报错。

主、子 Agent、摘要与视觉审核共用同一个 `ReasoningChatOpenAI` 重试策略，重试次数只在 `agent.llm.max_retries` 配置一次（总尝试数 = 1 + max_retries，0 表示关闭）；SDK 自带重试强制关闭，httpx 无隐藏重试，避免重复计数。每个物理模型请求（含 Tutor、Explorer、Worker、SubAgent、摘要与视觉）都通过真实 HTTP Header 携带 `X-Run-ID` 与唯一 `X-Call-ID`；模型层重试循环中每次实际重新发起请求重新生成 `X-Call-ID`，并校验 ModelGate 回显的 `X-Run-ID`/`X-Call-ID` 与请求一致。模型层统一采用约 0.5→8 秒指数退避与向下抖动，并遵守 429/5xx 的 `Retry-After`（单次等待上限 30 秒）；连接中断、超时、限流、408/409 与 5xx 可重试，鉴权、400、上下文溢出与协议错误不重试。流式首包前重放不会向用户展示重复正文；已产出有效分片后的断流保留已提交有效上下文及工作区文件，供续轮或“继续执行”恢复，已完成文件操作不重放。非流式调用（如视觉审核）传输失败自动重试。修改配置或提示词后重启后端生效。

1. **单次大工具结果转存**由 DeepAgents `FilesystemMiddleware` 负责，将适用工具的长输出保存到会话 `large_tool_results/`，返回文件路径和预览。`ls/glob/grep/read_file/edit_file/write_file/delete` 不经过这条通用转存路径，另有原生结果限制、分页等处理。
2. **旧工具清理**由 `ToolHistoryMiddleware` 按完整请求的文本估值触发。达到阈值后，从旧到新处理可清理的工具结果，保留最近 `tool_results_keep` 条。正文变成 `[cleared]`、artifact 清空；工具名、调用 ID、调用/返回配对、状态以及短参数仍保留。没有按工具名称豁免，`read_file` 的旧结果也可清理。
3. 旧工具清理按预算替换有效工作上下文中的工具结果与长参数；定稿输入层将替换提交到 Graph 并随快照保存，下一轮复用清理结果。用户可见历史由 Message 与 RunEvent 保存。
4. **滚动摘要**沿用 DeepAgents 的分区、工具配对、归档和溢出恢复。被摘要前缀归档到 `conversation_history/<session_id>.md`，有效请求变成“摘要 HumanMessage + 保留的最近历史”。摘要消息带 `lc_source=summarization`；摘要模型固定关闭思考，使用同一轮模型客户端并由模型层统一重试策略处理传输层故障。
5. 框架把 `cutoff_index`、`cutoff_message_id`、`summary_message` 等记录到 `_summarization_event`。`stream_graph` 直接调用官方事件投影函数获得有效快照，不自行猜测摘要覆盖了多少消息。原始 Graph 状态仍保留，跨轮只存投影后的消息；下一轮恢复的列表已含摘要，无需再次加载事件并重复追加摘要。
6. `stream_graph` 消费工具开始事件记录调用，按调用 ID 用 Tutor 校验通过的回复对齐流式正文。完整回复事件只在图内传递。仅在根图消息通过工具配对校验后更新工作快照；工具批次完整归并后才发 `checkpoint`。Service 最多每两秒保存一次中间检查点，最终回答与最终快照一起提交。子代理状态不会写进 Tutor 的上下文；Tutor 只收到 `task` 的返回，子代理的工具进度进入运行事件，供界面回放。

摘要归档发生在工具历史清理之后，因此归档里可能已经是 `[cleared]`；它不是完整展示轨迹的替代品。归档失败时官方仍可能继续摘要，摘要中的历史文件指针会相应缺失。项目不会宣称此时原文已经成功归档。

### `agent.context` 参数

输入预算 `input_budget` 完全由 ModelGate 按模型规格与网关侧 `token.safety_ratio` 计算，并通过 `/v1/models/spec` 与 `/v1/tokenize` 返回；Mentorly 不保留本地预算公式或安全比例常量。该预算在 Tutor、Explorer、Worker 中共用；计量包括动态系统提示词、实际披露的工具 Schema 和有效历史。上下文计量与工具定义计数统一调用 ModelGate `POST /v1/tokenize`：`heuristic` Tokenizer 显式标记为估算，图片依据模型 `supports_vision` 按固定 1024 Token 计入并标记 `media.exact=false`，Base64 正文不进入估算请求。相同上下文在 `ModelRuntime` 内按内容摘要缓存 RPC 结果（仅缓存计量，不缓存 Usage），工具裁剪、滚动摘要重新估算与运行追踪复用同一批次结果；ModelGate 不可用或能力不足时直接报错，不回退到本地估算或旧计数。

上下文计量结果是“网关计量快照”，**不是调用 Usage**；会话 `context_tokens/context_breakdown` 与 SSE `context` 事件来自该快照并用于展示与断点恢复。模型单次调用的标准 Usage 由 ModelGate 在响应中返回并转发到 SSE `usage` 事件；Run 累计 Usage 只通过 `GET /v1/usage/runs/:run` 或 `POST /v1/usage/query` 查询，Mentorly 不本地累计、不持久化，也不做旧值兜底。缓存展示只来自网关 `RunUsage.cached_tokens`，Mentorly 不解析供应商 cached 字段。

上下文计量客户端在 `app/agent/runtime/model_gate.py`，观测事件在 `app/agent/harness/metrics.py` 与 `app/agent/harness/middleware/trace.py`。摘要、工具历史裁剪与运行追踪共用同一 ModelGate 运行时；裁剪结果通过中间件 `Command` 回写到 Graph 并随有效上下文保存。

| 参数 | 语义 |
|---|---|
| `summary_trigger_ratio` | 完整有效请求达到 `input_budget × 比例` 时启动压缩：先一次性清理除最近 `tool_results_keep` 条外的旧工具结果；若仍达到阈值则触发滚动摘要（自动保留 `summary_trigger_ratio × 0.5` 的可用近期历史）；硬预算溢出也可触发官方恢复 |
| `tool_results_keep` | 工具历史清理时保留的最近工具返回条数，不是对话轮数 |
| `image_history_keep` | 跨轮快照额外保留的最近历史用户图片张数；当前真实用户提问图片优先保留，工具历史图片转文件引用 |

模型上下文窗口、最大输出 Token、Tokenizer 与视觉/工具能力由 ModelGate 的 `models.json` 与 `/v1/models/spec` 提供；Mentorly 不再配置 `agent.context.context_window`、`agent.llm.max_output_tokens` 或 `agent.llm.image_inputs`。

单条工具输出自动落盘阈值（4096 Token，约 16KB 文本）与摘要保留系数（触发比例的 50%）为内部工程不变量；输入预算由 ModelGate 统一给出（例如网关按安全比例计算的 `input_budget`）。固定提示词和工具定义本身超过预算时，摘要无法解决，直接报错；不会删除用户当前问题来伪装成功。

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
- 内部模型消息使用规范 LangChain 内容块：每张用户图片前附带稳定附件说明文本（`attachment_id`、文件名与虚拟原件路径），图片块携带 `deepagents_blob` 等 Blob 引用元数据，文档块显式标注 `content_state`（`full`/`excerpt`/`reference`/`unavailable`）。Harness 在进入 Agent Graph 前把图片持久化到对话工作区 `/blobs/<sha256>`，框架 `FilesystemMiddleware(offload_binary_content=True)` 在模型请求前自动恢复为标准多模态图片输入；初始与后续检查点、MySQL/Redis 快照均不含 Base64。模型图片输入能力由 ModelGate 模型规格的 `supports_vision` 决定，运行时写入 `model.profile`；框架原生 `UnsupportedContentMiddleware` 按最终 `model.profile` 过滤本次请求。快照保持模型无关：当前真实用户图片与最近 `image_history_keep` 张历史用户图片保留可恢复引用，更早图片与工具生成图片折叠为附件引用，重复快照幂等。
- 无论首轮还是多轮，触发滚动摘要时都完整保护当前轮用户消息的图文顺序与工具配对；首轮长工具链可分段压缩旧工具调用对，尾部超大工具输出走官方卸载，本轮文档正文超预算时先收敛为全文引用，仍超限则明确报错。工具返回的内联媒体先保存到 `.temp/tool-media/`，原生读图直接引用原件，不生成重复 blob。
- 主模型为原生多模态时，用户图文按原始顺序直接发送给主模型；纯文本模型自动过滤图片块，仅保留文字与附件引用并按需调用 `review`。`review` 工具与 `agent.vision` 配置始终保留，不受主模型能力影响；系统不探测图片能力、不按模型名称猜测、也不自动切换主模型。
- `review` 只接受当前角色挂载中的虚拟路径或 HTTP/HTTPS 图片地址，调用成功且定位到本会话已发送附件时自动回传独立分析；Tutor 与 Worker 对图片或文档的直接分析通过统一的末尾结构化标注 `<attachment_analyses>` 回传（由 `ModelResponseMiddleware` 校验本轮读取记录、剥离标注后随回答在同一收尾事务落库），不增加额外模型轮次。
- 摘要固定关闭思考，不依赖摘要记忆附件列表或最近数量上限；跨多次摘要和服务重启后，通过 `find_attachments` 与 `search_document` 按发送顺序和索引精准定位原件、历史分析分组及文档章节。
