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
├── core/                         系统公共基础能力
│   ├── config.py                 强类型配置加载（config.yaml）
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
│   ├── account.py                账号认证与默认模型 Key 获取
│   ├── learner_profile.py        聊天自动生成学习画像、只读记忆投影与后台增量更新
│   ├── chat.py                   会话 CRUD、消息历史、附件与产物访问控制
│   └── runs.py                   唯一运行编排、模型运行时组装与单进程内存实时事件流
├── models.py                     SQLModel 表结构（api_keys/usage_records 由 ModelGate 维护）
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
    ├── compaction.py             主 Agent 上下文压缩、短锚点、4 段摘要与字符估算兜底
    ├── execution/                单轮执行：contracts.py、errors.py、stream.py、middleware/*
    ├── llm.py                    ModelGate 能力快照、模型客户端、上下文估算与网关协议适配
    ├── mcp/                      runtime.py（连接与会话）、middleware.py、tools.py
    ├── sandbox.py                虚拟挂载、路径与 Shell 沙箱、进程组生命周期、build_backend
    ├── roles/                    tutor.py（单主 Agent 显式装配中间件与工具）
    ├── tools/                    attachments.py、knowledge_search.py、web_fetch.py、web_search.py、vision.py
    └── prompts/                  loader.py、system.md、middleware/{skills,todo}.md、profile/extract.md
```

### 显式调用链路

```text
HTTP 入口：main.py → JWTAuthMiddleware → RequestLogMiddleware → api/routes/*
认证：routes/auth.py → services/account.py → models.User + core/security.py
      注册提交 → services/account.py → POST /api-keys/default → 直接获取网关返回的默认 API Key 明文
画像：routes/profile.py → services/learner_profile.py → models.LearnerProfile + storage/workspace.py
      成功运行终态 → LearnerProfileUpdater 后台增量抽取 → 更新画像并渲染只读 AGENTS.md（注册与首次读取不初始化）
API Key：ModelGate 独占签发、加密保存与解密获取；Mentorly 通过用户 JWT 调用管理接口获取默认 Key，
           仅在当前模型客户端内存使用，不读取或解密 api_keys 密文。
           ModelGate 负责 API Key 管理接口（JWT）与推理/目录接口（API Key）；Mentorly 不提供 Key 管理路由/面板
模型目录：routes/models.py → RunService.list_models/select_model → ModelGate GET /v1/models（API Key，ModelGate 侧使用 Redis 缓存选择）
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

`api/` 只负责 HTTP/SSE 传输、共享依赖注入与错误信封；`services/` 负责业务规则、授权、事务边界与外部协作编排；复杂会话、消息、附件与运行查询分别收口在 `repositories/{conversation,messages,attachments,runs}.py`，简单模型查询仍由 Service 直接使用 SQLModel，避免无意义的透传仓储层。知识库领域统一收口在 `rag/`，Agent 仅通过 `rag.store.search` 访问只读检索，不导入 `rag.service` 或数据库层。`services/runs.py` 是运行唯一编排者，通过会话、消息、附件服务与各自仓库在单事务中落库；`services/run_events.py::RunEventBus` 作为注入钩子只做当前进程内存事件转发与用户状态分发，不读写数据库。`TutorAgent.create_run` 在内部解析用户 API Key 与 ModelGate 目录快照、创建本轮 LLM，并直接接收 `services/messages.py::load_history` 加载的 `MessageHistory`，由 `agent/execution/history.py::build_history` 一次性构建历史消息；Agent 通过 `stream_graph` 只产出 `LiveEvent`、`PersistMessage` 和 `RunResult`，不导入业务服务、数据库模型或仓储层。

数据库只存消息（`user/assistant/tool`）、附件文件实体与消息内容块中的附件引用；不保存上下文快照、运行时间线、附件分析、断点或思考正文。消息 `content_blocks` 保持用户输入的原始有序块结构，工具调用参数按 LangChain 规范 `tool_calls` 原样保存。单主 Agent 在 `roles/tutor.py` 显式装配中间件与工具。被替代的旧平铺模块路径已彻底删除，不保留旧路径转发文件。

### ModelGate 边界、模型、上下文与 Usage 口径

| 能力/数据 | ModelGate | Mentorly |
|---|---|---|
| 模型目录、当前模型与能力 | `GET /v1/models` 返回标准 OpenAI `{object:"list", data:[...]}`，目录项带 `max_input_tokens` / `max_output_tokens` / `image_inputs` / `image_tool_message` 与网关预算 `input_budget`，并附当前模型 `current`；`POST /v1/models/select` 保存选择 | 接口透传目录 JSON；`TutorAgent` 创建本轮 LLM 时通过 `load_model_runtime` 读取一次目录快照，`image_inputs` 决定多模态/纯文本消息构建与 profile，`review` 也按同快照解析视觉模型 |
| 模型请求参数 | `POST /v1/chat/completions` 使用标准 OpenAI 字段（含 `stream_options.include_usage`、`max_completion_tokens`、`stop`、`user`、`parallel_tool_calls`、`reasoning_effort`）；模型差异由网关按 `model.json` 中每个模型自身参数显式映射 | 前端 `reasoning`（`off`/`low`/`high`/`max`）在 `create_model` 中只映射为标准 `reasoning_effort`；标准 `ChatOpenAI(stream_usage=True)` 请求标准 SSE usage chunk；不发送自定义字段、厂商字段或本地输出上限 |
| 模型调用 | `POST /v1/chat/completions` 鉴权、转发与标准 Usage 记录 | 只使用标准 `ChatOpenAI`；`create_model` 是薄工厂，不挂自定义请求/响应钩子 |
| 上下文水位 | 模型目录提供标准 profile 字段 `max_input_tokens` / `max_output_tokens`；运行时预算由目录 `input_budget` 给出 | `MainContextMiddleware` 用最近标准响应 `usage_metadata.input_tokens` 与目录预算触发清理/摘要，并在标准 `context_length_exceeded` 错误时压缩重试，推送上下文事件 |
| Usage 归一化、持久化与聚合 | `usage_records` 唯一数据源 | 当前不调用 `/v1/usage/*`，不在本地聚合或持久化 Usage；`RunResp` / `MessageResp` 不承载用量字段 |

统一数据流：

1. **模型选择与准备**：`GET /api/v1/models` 与 `POST /api/v1/models/select` 读取 ModelGate 标准模型目录并维护用户选择；每轮 Run 用用户 API Key 读取一次 `GET /v1/models`，把 `current` 与全部模型 profile 能力保存为不可变 `ModelRuntime` 快照。
2. **模型调用**：`TutorAgent.create_run` 解析凭据与目录快照并创建本轮 LLM，随后在 `agent/execution/history.py::build_history` 按 `image_inputs` 一次性把数据库消息行构建为 LangChain 历史消息并流式执行；`create_model` 只调用标准 `ChatOpenAI(profile=..., reasoning_effort=..., stream_usage=True, default_headers={"X-Run-ID": run_id})`。请求发送标准 OpenAI 字段，不发送自定义字段、本地输出上限覆盖或调用头。
3. **上下文压缩**：`MainContextMiddleware` 用最近响应 `usage_metadata.input_tokens` 与目录 `input_budget` 按 `agent.context` 配置的清理与摘要比例处理旧工具结果与历史消息；收到标准 `context_length_exceeded` 时先清理旧工具再摘要并有限重试。摘要复用当前运行模型，只影响本次运行图状态，不写入数据库上下文快照。
4. **持久化与收尾**：Agent 流只产出实时事件、已完成消息与终态；完成的助手/工具消息立即写入 `messages`，终态写入 `agent_runs`。Usage 的查询与汇总属于 ModelGate 侧职责，不在 Mentorly 本地持久化。

Mentorly 当前使用的 ModelGate 端点：

- `GET /v1/models`：使用用户默认 API Key；返回标准 OpenAI 模型列表与 profile 能力快照。
- `POST /v1/chat/completions`：使用用户默认 API Key；标准 Chat Completions 请求（含可选 `reasoning_effort`）。
- `POST /api-keys/default`：使用当前用户 JWT；按用户幂等签发或复用默认 API Key。
- ModelGate 另提供 `/v1/usage/*` 等 JWT 计量接口；Mentorly 当前代码不调用它们。

### 用户 API Key 与默认凭据

- ModelGate 与 Mentorly 使用同一 MySQL schema。`api_keys` 和 `usage_records` 由 ModelGate 写入，管理与查询接口使用 JWT，推理与目录接口使用 API Key；两类认证均检查 `users.status`。每个用户的 API Key 仅归属本人，互不共享。
- 注册先提交用户，再通过用户 JWT 请求 `POST /api-keys/default`。网关锁定用户行并原子保存摘要和密文，返回该用户默认 Key 明文；注册成功时可返回一次默认 Key，网关暂不可用时保留注册结果，首次创建模型客户端再次申请。加密密钥只由 ModelGate 持有。
- 默认凭据由 `services/account.py::resolve_user_api_key` 通过用户 JWT 调用网关 `POST /api-keys/default` 获取，并只在内存返回；`RunService` 在创建 LLM 客户端时按 Run 用户解析该 `mg_` API Key，并读取一次模型目录快照，把当前模型与目录能力一起固定到本轮运行；聊天模型客户端只携带这个 API Key，不携带 JWT。`GET /api/v1/models` 与 `POST /api/v1/models/select` 在模型入口读取目录并维护选择；目录中不存在当前模型时明确报错，不静默切换。
- Key 创建、查询、重命名和撤销由 ModelGate 管理。Mentorly 仅在注册成功后一次性展示默认 Key。
- 模型调用使用用户自己的 API Key；ModelGate 只按 `user_id` 限流（`ratelimit:user:<user_id>`）并聚合 Usage，不同用户相互隔离；`usage_records` 保留 `api_key_id` 用于调用关联与审计，无 `project_id`。`AgentRun` 只持久化状态、动作、错误与时间字段，不保存 Usage 或模型窗口快照。
- 会话列表、消息历史与运行事件读路径不要求调用 ModelGate Usage 接口；当前后端不本地汇总 Usage，ModelGate 不可用时不会伪造 Token 数据。

知识库从环境变量 `OPENCODE_API_KEY` 读取凭据，直接调用 `rag.base_url` 下的嵌入接口，默认使用 `qwen3-embedding-8b`（4096 维）。公共语料导入方式见[知识库说明](knowledge_base/README.md)。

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

- 后端直接读取仓库中的 `server/config.yaml`。
- 必填项：`database.url`（`mysql+aiomysql://...`，必须与 ModelGate 的 `database.mysql.database` 指向同一个 MySQL schema）、`jwt.secret_key`、`model_gate.base_url`（SDK 基地址，约定以 `/v1` 结尾；控制面 `/api-keys/default` 使用去掉 `/v1` 后的根地址）。`MODELGATE_KEY_ENCRYPTION_KEY` 只由 ModelGate 设置，用于加密与复用默认 API Key，Mentorly 不读取该变量。ModelGate 管理接口与 `/v1/usage/*` 使用 JWT，ModelGate 的 `MODELGATE_JWT_SECRET` 应与签发方保持一致；`/v1/chat/completions`、`/v1/models` 与 `/v1/models/select` 使用用户 API Key。Mentorly 不保存或使用任何项目服务令牌。模型目录、当前模型选择、模型 profile 能力（`max_input_tokens`、`max_output_tokens`、`image_inputs`、`image_tool_message`、`input_budget`）、上下文预算与输出上限全部由 ModelGate 持有（模型定义位于 `model-gate/model.json`）；Mentorly 每轮在构建消息前读取一次目录快照，按 `image_inputs` 选择消息构建函数，不保存静态能力开关，也不接收旧 `llm_options` 或客户端预算字段。
- 数据库可用 `docker compose up -d mysql` 启动；Mentorly 与 ModelGate 使用同一 MySQL schema，`api_keys`/`usage_records` 的 schema 与迁移由 ModelGate 维护，其余业务表由 `SQLModel.metadata.create_all` 启动时创建。`create_all` 与 ModelGate 的 AutoMigrate 都不会删除旧列或修改已有表；结构变更（包括去项目化与单表化后的 `api_keys` schema）不写迁移脚本，直接删除并重建整个开发数据库。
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

文件工具与 Shell 统一使用工作区相对路径：`attachments/` 为可读写附件目录，`.temp/` 为过程文件，`output/` 为交付产物（工作区其他位置可自由组织中间文件、项目与依赖）；文件工具同时接受以 `/` 开头的工作区虚拟路径，只读技能挂载为 `/skills/`，主 Agent 记忆入口为 `/memory/AGENTS.md`。工作区自动写入 CommonJS `package.json`，`SkillReadMiddleware` 对 `/skills/**/SKILL.md` 自动返回完整内容。`paths.skills`（默认 `server/.agents/skills`）是唯一技能来源目录，由 `build_backend` 整体只读挂载到 `/skills/`；官方文档技能与自定义 `academic-document-style`（`SKILL.md`、`references/*.md` 与 `scripts/` 下的编写构造器/版式检查）共用同一挂载点和现有 `SkillsMiddleware(sources=["/skills/"])`。运行开始只加载 frontmatter 元数据，任务需要时再按 `SKILL.md` 指引读取参考文件或运行技能脚本；运行时或配置文件不维护字体别名、排版规则。主 Agent 始终以只读方式挂载 `/memory/AGENTS.md`（系统由画像自动渲染，可能尚不存在），并拥有 `ls/read_file/write_file/edit_file/delete/glob/grep/execute` 完整工具与 Shell 执行权限。宿主机绝对路径（如 `/Users/...`、`/home/...`、`/tmp/...`）传入文件工具会被共享路径护栏直接拒绝，避免被误拼成工作区内的嵌套目录。

Shell 使用宿主机真实路径，以 `workspace/chat/<user_id>/<conversation_id>/` 为初始目录；主 Agent 在工作区内拥有完整读写执行权限。所有文件工具与 Shell 显式路径共享统一的真实路径归属校验（覆盖路径穿越、符号链接逃逸与不可信硬链接）。公共权限规则与越权拒绝规则统一写入 `system.md` 并由 `prompts/loader.py` 装配给单主 Agent。Shell 护栏仅拦截明确越权路径与少量宿主机高危操作（提权、关机、磁盘/挂载/内核/防火墙/系统服务等），默认放行工作区内正常命令。错误应区分 `Permission denied`、`Command not found`、文件不存在、应用层拒绝、依赖缺失、超时与环境配置异常。

**部署边界**：当前方案是应用层工作区约束与常见误操作防护，不提供操作系统级隔离，无法防御任意恶意程序读取宿主机文件，配置文件/密钥等仍需在部署层面保护；面向不可信的多租户提供任意代码执行前必须引入真实隔离环境。每轮运行通过 `ProcessTracker` 和独立 POSIX 进程组跟踪自己启动的前台命令：用户取消、命令超时或服务关闭时，先终止本轮拥有的前台进程组并等待回收，再释放会话占用，不扫描也不触碰其他会话进程；原生输出超限会截断。启动自检仅检查核心目录，不探测 Agent 软件依赖。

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

重新生成提交 `{"action":"regenerate","reasoning":"off","turn_id":轮次ID}`，续跑提交 `{"action":"resume","reasoning":"off","turn_id":轮次ID}`。`reasoning` 是每轮必填的前端模型档位，只接受 `off`/`low`/`high`/`max`；Mentorly 在 `create_model` 中将其映射为标准 OpenAI `reasoning_effort`（`none`/`low`/`high`/`xhigh`）后再发送给 ModelGate。缺失 `reasoning`、旧 `xhigh`/`medium`、旧 `llm_options`、未知字段、客户端预算字段、空 content 隐式重生成、字符串 content 与独立 attachment_ids 数组均被拒绝。

| 数据 | 保存位置 | 用途 |
|---|---|---|
| 对话事实消息 | `Message` (`user/assistant/tool`) | 同时承载历史展示、模型上下文和续跑；`content_blocks` 保存原始有序内容块，按 `created_at/id` 顺序直接还原历史，工具调用与结果成对保留 |
| 轮次与附件 | `ConversationTurn` + `Attachment` | 消息按 `user_id/conversation_id/created_at/id` 排序；附件按 `(user_id, conversation_id, sha256)` 唯一保存文件实体，出现位置由消息内容块引用，上传不创建草稿轮次 |
| 运行状态 | `AgentRun` | 只有动作、状态、错误与起止时间；不存时间线、耗时指标或 Usage |
| 实时事件 | 单进程内存通道 | 活跃运行按整数序号续读；结束关闭通道；晚到或重启后由数据库终态补发 end；不承担事实存储 |
| 用户长期画像 | `LearnerProfile` 与 `/memory/AGENTS.md` | 成功对话后由系统异步增量生成结构化画像（含知识图谱），并把只读投影供主 Agent 按需读取；新用户不预置默认画像，不写入当前会话附件目录或分析结论 |

无文字层 PDF 保留原件，模型可按需将页面转为图片。历史图片与文档保留文件入口与引用，主 Agent 可调用 `review`。服务不会将文件路径当作已识别的图片描述；消息接口返回 `turn_id` 与有序 `content_blocks`（图片/文件块内联附件元数据），前端按顺序直接还原图文内容。

### 开发库结构重建

正常启动只执行 `create_all`，只创建缺失表，不自动删除或变更已有表。修改 `server/app/models.py` 后，如开发库已有旧结构（包括移除 `agent_runs.usage` 与 `messages.tokens`、新增聊天附件表或凭据表），请关闭后端并删除当前 `database.url` 指向的整个开发数据库，再重新启动服务自动建表；仓库不提供迁移脚本或兼容列。旧聊天、附件与凭据数据库记录会随之删除，磁盘上的工作区需自行决定是否保留；`/memory/AGENTS.md` 会在画像更新或下次运行时按当前数据库重新渲染。

### 模型请求经过哪些处理

单主 Agent 在 `roles/tutor.py` 内显式装配完整中间件栈：自身系统提示由 `prompts/loader.py::build_system_prompt` 从 `system.md` 与动态路径装配，工具集合、模型调用上限、观测/工具作用域、`SkillReadMiddleware`、工具错误处理、可选动态 MCP、`MainContextMiddleware`、`SkillsMiddleware`、`FilesystemMiddleware(offload_binary_content=True)`、`PatchToolCallsMiddleware`、`UnsupportedContentMiddleware` 与 `ModelRefusalMiddleware`。请求只通过标准 `ChatOpenAI` 发送字段与映射后的 `reasoning_effort`，不发送自定义字段、`llm_options` 或输出覆盖。

`model_gate.timeout_seconds` 交给标准 `ChatOpenAI` 的 HTTP 超时；`model_gate.max_retries` 直接交给 OpenAI SDK（总尝试数 = 1 + max_retries），由 SDK 对连接/超时、429、408/409 与 5xx 做相对标准重试并遵守 `Retry-After`；鉴权错误、400、上下文溢出与协议错误不重试。`llm.py` 只保留目录加载与一个薄的 `create_model(runtime, *, streaming, reasoning, model=None, run_id="")` 工厂，返回标准 `ChatOpenAI`，不实现自定义客户端协议、请求钩子、响应头解析或流完整性适配。

流式与非流式均由标准 `ChatOpenAI` 执行；错误沿用 OpenAI SDK / LangChain 标准异常类型。`review` 使用 `agent.vision.model` 覆盖模型，留空时当前模型支持视觉则复用，否则回退网关目录中首个支持视觉的模型；使用标准非流式 `ChatOpenAI` 调用并携带本轮 `run_id`。

上下文压缩由 `MainContextMiddleware`（`agent/compaction.py`）使用目录 `input_budget` 与最近一次标准响应 `usage_metadata.input_tokens` 更新水位；尚无 usage 时按中文 1 字≈1 token、ASCII 4 字符≈1 token 做压缩触发兜底，估算值不推送 SSE 水位：

1. 上次响应水位达到 `clear_tools_ratio` 时，将除最近 `tool_results_keep` 条外的旧工具结果替换为占位文本，并保留旧工具调用中的短锚点参数（`file_path/path/command/query/url/attachment_id` 等）；修改通过 `Command` 写回本次运行图状态，不改写数据库历史。
2. 水位达到 `summarize_ratio` 且已通过 `target_ratio` 冷却线时，在不拆散 AI/工具调用配对的安全切分点前，使用当前模型生成 4 段中文摘要（保留工具调用轨迹与短锚点），并保留最近 `summarize_keep_messages` 条消息；摘要后需回落至 `target_ratio` 以下才能再次触发摘要。
3. 模型返回标准 `400 context_length_exceeded` 时，先清理旧工具，再摘要旧历史并最多重试两次以恢复调用。
4. 阈值、保留条数与 `0` 禁用语义均来自 `agent.context` 配置；压缩只影响本次运行的内存图状态，过程通过 SSE `context` 事件反馈，不写入数据库快照，也不归档派生文件。

`stream_graph` 将 LangGraph 流转为实时 `LiveEvent`、待落盘 `PersistMessage` 与唯一 `RunResult` 终态：模型分片按消息 ID 对齐思考/正文，根图 `model`/`tools` 节点新增的 AI/工具消息立即由 `RunService` 落库，中间件钩子节点对图状态的内存改写（如补齐中断工具回执、摘要）不写入数据库；运行结束后在单一事务中写入终态。

### `agent.context` 参数

| 参数 | 默认值 | 语义 |
|---|---|---|
| `clear_tools_ratio` | `0.72` | 最近标准 usage 水位达到输入预算占用比例时清理旧工具结果；`0` 禁用 |
| `summarize_ratio` | `0.85` | 最近标准 usage 水位达到输入预算占用比例时生成历史摘要；`0` 禁用 |
| `tool_results_keep` | `5` | 工具历史清理时保留的最近工具返回条数，不是对话轮数 |
| `summarize_keep_messages` | `8` | 生成摘要时保留的最近消息条数，切分点不拆散工具调用配对 |
| `target_ratio` | `0.50` | 摘要后需回落到该水位比例以下才重新允许摘要；`0` 禁用冷却线 |

上下文压缩水位由 `MainContextMiddleware` 按最近标准响应 `usage_metadata.input_tokens / input_budget` 控制（无 usage 时仅以字符估算兜底触发，不推送 SSE 水位）：先按 `clear_tools_ratio` 清理旧工具结果，再按 `summarize_ratio` 生成 4 段摘要并受 `target_ratio` 冷却线约束；标准 `context_length_exceeded` 错误触发应急清理/摘要重试。

模型能力不再由 Mentorly `agent` 顶层静态配置决定：每轮在 `TutorAgent` 创建 LLM 时通过 `load_model_runtime` 读取 ModelGate 标准模型目录中的 profile 字段 `image_inputs`、`image_tool_message`、`max_input_tokens`、`max_output_tokens` 与 `input_budget`；`image_inputs` 决定 `build_history` 对最新轮附件块是生成图片块与文档展开文本，还是生成纯文本与 `review` 指引，`create_model` 据同一快照生成标准 `ChatOpenAI.profile`。模型输出上限、默认思考档位、Token 估算参数与各模型请求参数由 ModelGate 按 `model.json` 中该模型自身的配置处理，Mentorly 不在请求中注入本地输出上限或自定义字段。旧 `agent.context_window`、`agent.max_output_tokens`、`agent.supports_vision`、`agent.supports_tools`、`llm_options` 与自定义网关协议均已删除。用户默认 API Key 由 ModelGate 签发、加密保存并按用户返回，Mentorly 仅在创建模型客户端时通过用户 JWT 获取明文，聊天调用只使用该 API Key，不使用全局 Key 或 JWT。

固定提示词和工具定义本身超过预算时，摘要无法解决，直接报错；不会删除用户当前问题来伪装成功。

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
- `agent/execution/history.py::build_history` 是唯一消息构建函数：按消息 `role` 直接还原 Human/AI/Tool 消息；用户消息按 `content_blocks` 顺序构建，`vision` 只决定最新轮图片是否转标准图片块，其余块在文本/多模态模型下保持文本块；历史轮图片与文档仅输出引用。所有 LangChain 消息使用稳定 `db:{messages.id}` 作为 ID。
- 框架 `FilesystemMiddleware(offload_binary_content=True)` 在模型请求边界把内联图片卸载为 `/blobs/<sha256>` 内容寻址文件并在恢复时校验摘要，多模态模型仍收到标准多模态输入；MySQL 与内存事件通道不保存 Base64 正文。`create_model` 把目录 `image_inputs` / `image_tool_message` 真实写入标准 `ChatOpenAI.profile`：多模态模型直读用户图片与 `read_file` 图片工具结果，文本模型由 `UnsupportedContentMiddleware` 过滤残留图片块。
- `PersistMessage` 直接携带 `content_blocks` 与 LangChain 规范 `tool_calls`；失败/取消收尾在 `finalize_run` 中为未完成的工具调用补写占位回执，数据库历史本身保持调用链自洽。`MainContextMiddleware` 的清理与摘要仍只作用于本次运行内存请求副本。
- 多模态模型收到图片块时直接理解，工作区图片也可通过 `read_file` 返回多模态内容；文本模型的图片消息只包含路径与 `review` 指引，Agent 必须调用 `review` 获取图片内容。`review` 是通用图片分析工具，对多模态与文本模型均可用，可分析附件、工作区或历史图片、远程图片中的文字、表格、数值、画面内容与可见问题，不设总调用次数；每轮所有工具调用共享 `review` 并发闸门（最多同时 5 个），超出排队等待。
- `review` 只接受当前授权挂载中的虚拟路径或 HTTP/HTTPS 图片地址，通过 `ModelRuntime.resolve_review_model` 选择视觉模型（`agent.vision.model` 显式覆盖 → 当前视觉模型 → 目录首个视觉模型），使用标准 `ChatOpenAI` 临时客户端发起视觉调用，返回的分析文本作为工具结果供模型继续回答。
- `search_knowledge`、`web_search`、`webfetch` 共享每轮 5 个并发闸门，不限制总调用次数；`academic-document-style` 提供 DOCX/PPTX/XLSX/PDF 编写构造器和 `scripts/check_layout.py`，先覆盖结构/几何校验，需要图片分析或视觉检查时再调用 `review`。

- 摘要沿用当前运行模型客户端；需要定位历史附件时用无参 `list_attachments` 按发送顺序列出全部已发送记录（含 `path` 可读路径）。通读提取正文用 `read_document`，每页 8 KiB 并按页头 `next_offset` 逐次续读直至 `null`；局部检索直接用 `grep` / `read_file` 读取 `path`。
