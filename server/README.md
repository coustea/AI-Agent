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

普通业务按 Controller → Service → 数据访问/Model 组织；前端 React 页面承担展示层，后端返回 JSON 或 SSE，不额外创建服务端页面模板。

```text
app/
  main.py                应用启动、依赖装配与路由注册
  controllers/           auth、profile、chat 的 HTTP/SSE 控制器
  services/              认证、画像、会话及后台任务的业务事务
    inputs.py            从附件记录构建本轮输入、提取及检索文档
  schemas/               HTTP 请求与响应模型
  repositories/chat.py   已有的会话与附件查询，提交事务由 Service 负责
  models.py              SQLModel 表结构
  agent/                 独立 Agent 模块
    contracts.py         授权目录、单轮输入上下文、事件及结果契约
    tutor.py             主 Agent 装配和执行入口
    worker.py            执行子 Agent
    explorer.py          只读探索子 Agent
    middleware/          上下文裁剪、摘要、工具权限及调用跟踪
    tools/               搜索、视觉与 MCP 工具
    model.py             模型客户端与流式协议处理
    messages.py          模型消息转换与历史上下文处理
    images.py            请求前图片编码与本轮缓存
    stream.py            图执行事件与有效上下文快照
    backend.py           DeepAgents 文件系统与 Shell 装配
    prompt.py、prompts/   提示词加载与模板
  attachments/storage.py 上传格式校验、原件存储与文档解析
  workspace.py           共用路径检查、原子写入及产物文件访问
  security.py            JWT、密码与请求身份上下文
  middleware/jwt.py      HTTP 认证及请求日志，与 Agent 中间件分开
  config.py、db.py       配置与数据库连接
```

调用链：`controllers/chat.py → services/chat.py → agent/tutor.py → 模型/工具`。Controller 负责传输，Service 负责用户归属、会话占用、任务取消、事件落库、答案保存和画像同步。Agent 接收准备好的消息和授权目录，执行推理及工具调用，并返回事件和结果；不导入业务服务、HTTP schemas、ORM 模型或数据库会话。

数据库只存图片路径与附件元数据，编码发生在 Agent 请求模型之前。各 Agent 仍在各自文件显式装配中间件。原 `app/chat`、`app/auth`、`app/profile` 源码已迁出，不保留旧路径转发文件。本次分层不改变 API、配置字段或数据库表，无需重建数据库。

---

## 1. 为什么必须在启动前装完

Agent 的任务是生成产物，而不是安装环境。技能脚本在缺少依赖或模型时报真实错误，不会现场安装或切换供应商。

| 机制 | 代码位置 | 后果 |
|------|----------|------|
| Shell 原生系统环境 | `app/agent/backend.py::build_backend`（`LocalShellBackend(..., inherit_env=True)`） | 原生继承宿主机 `PATH`/`HOME` 等系统环境，不从代码注入 `env=`；业务变量按 `execution_paths` 使用或导出 |
| 工具必须能被“查到” | `app/agent/prompt.py::build_execution_paths` | 文件工具用 `files_*` 虚拟路径，Shell 用 `shell_*` 真实路径；Agent 按需设置单次命令的 `PATH` |
| TTS 强制离线 | `.agents/skills/kokoro-tts/scripts/kokoro_tts.py` | 导入 torch 前设置 `HF_HUB_OFFLINE=1`，模型缺失时直接报错并打印下载命令 |
| 技能文档约定 | `.agents/skills/*/SKILL.md` | 明确“安装属于部署工作，生成任务不下载模型或安装依赖” |

> **PATH 的实际影响**：Agent Shell 通过 `inherit_env=True` 继承启动服务进程时的宿主系统环境；请确保部署工具位于服务进程可见的系统 `PATH` 中，并将需要额外加路径的工具（如 macOS `soffice`）在命令中显式加入 `PATH`。

---

## 2. 一键安装脚本

在仓库根目录运行统一安装脚本，支持 macOS、Debian/Ubuntu、Fedora：

```bash
bash script/install_system_deps.sh
```

脚本无参数，检查已有依赖并补齐缺项：系统库、后端 Python 包、Kokoro 模型、HyperFrames CLI 与 Chromium。不要用 sudo 启动整个脚本；安装系统包时脚本会按需提权。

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

**部署边界**：LocalShellBackend 不提供操作系统隔离，文件工具权限不限制 Shell。取消异步等待不保证终止宿主命令及其后代；原生输出超限会截断。面向不可信用户前必须提供真实隔离环境。

装配接口、修改文件、测试及限制的详细记录见 [Workspace / Filesystem 适配记录](WORKSPACE_REFACTOR.md)。

## 11. 消息、历史压缩与多模态输入

### 请求与持久化链路

```text
POST /conversations/{id}/runs
  controllers.chat.start_run：解析 action 和有序 content 内容块
  ChatService.start_run：校验会话/附件归属、会话占用，保存提问并注册运行
  ChatService._run：从会话 input_context 恢复原生消息，历史图片转为文字引用并清理上一轮推理
    services.inputs.build_user_message：文字 + 本轮原图路径 + 文档检索片段
  TutorAgent.stream_run：接收消息及已授权的工作区，创建本轮图
    各 agent 文件显式装配中间件
    stream_graph：输出执行事件，捕获工具配对完整的根图有效状态
  ChatService：批量持久化事件并唤醒 SSE 订阅者
  最终事务：可见答案 + 有效上下文 + 剩余事件 + done + 运行终态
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
| 可见问答 | `Message.content` JSON 内容块 | 只存用户原文和附件引用、助手正文，不存隐藏模型消息 |
| 工具过程与输出顺序 | `RunEvent` | SSE 重连；历史接口返回正文与工具事件，前端复用实时事件处理函数 |
| 运行状态及消耗 | `AgentRun` | 明确关联用户消息和回答；usage、错误、耗时不混入模型消息 |
| 模型工作上下文 | `Conversation.context_messages` | 原生角色、消息 ID、完整工具配对和摘要；下一轮唯一历史来源 |
| 上轮提问前的上下文 | `Conversation.input_context` | 只保留一份重生成快照；失败保留原答案和有效上下文 |
| 用户长期画像 | `/memory/AGENTS.md` 与画像表 | 仅 Tutor 按需读取，不每轮自动注入全文 |

历史图片保留文件入口与已有分析结论，需要重新观察时调用 `review`。服务不会将文件路径当作已识别的图片描述。历史接口在对应 image/file 内容块中补充 attachment 元数据，不再返回平行的 attachments、attachment_ids 或后端重建的 blocks。

### 旧聊天表的开发库重建

本次目录分层不修改表结构，无需执行重建。只有仍在使用旧版聊天表结构的开发库才需要下面的命令；不提供旧数据迁移或兼容层。关闭后端后，从 `server/` 执行：

```bash
uv run python reset_chat.py --apply
```

该命令仅重建当前配置库的 `conversations`、`messages`、`agent_runs`、`run_events`、`attachments`，保留 users、learner_profiles 和磁盘上的工作区/长期记忆。旧聊天和附件数据库记录会删除；已有磁盘文件不自动导入新会话。正常启动只执行 create_all，不自动删除表。

### 模型请求经过哪些处理

在 macOS 上，每个后台对话任务通过系统自带的 `/usr/bin/caffeinate -i` 临时阻止空闲系统休眠，覆盖附件准备、推理、工具执行、重试和结果保存。屏幕仍可自动熄灭。任务收尾后释放自己的电源断言，后端进程意外退出也会释放。合盖、手动睡眠或关机仍可中断任务。排查长时间停流时，可用 `pmset -g log` 对照休眠、唤醒和模型超时的时间。

各角色中间件在 `agent/tutor.py`、`explorer.py`、`worker.py` 内显式装配。就消息处理而言，顺序是：动态技能提示 → 文件中间件 → 内容能力过滤 → 工具历史清理 → 官方摘要 → 补回本轮原图、估算定稿文本、临时编码图片 → 模型重试 → 回复校验 → 模型客户端协议转换。Explorer 不装技能发现和写入工具。

`agent.llm.timeout` 同时控制 HTTP 各阶段和相邻流式数据块的等待上限，默认 300 秒；只要持续收到数据，生成总时长可以超过该值。SSE 心跳不算模型数据块，连续停流达到上限时关闭本次请求。SDK 异常直接使用 LangChain 的分类，模型层仅补充分片计时器的超时分类和协议完整性校验；日志记录已接收分片数、是否收到结束帧及底层错误链。

流式响应以合法 `finish_reason` 和完整工具参数作为完成边界。结束帧和用量帧到齐后主动关闭流，不再等待 HTTP 响应体排空。结束帧之前的断流或 TLS 建连失败必须重试；结束帧之后仅收尾连接失败时保留完整响应并记录警告，未收到的用量保持未知，不伪造统计。输出长度截断、工具参数残缺、鉴权失败仍明确报错。

主、子 Agent 与摘要共用该配置，重试次数由 `agent.execution.model_retries` 控制，默认额外重试 3 次（最多 4 次请求），按约 5/10/20 秒指数退避并加随机抖动；客户端关闭 SDK 内部重试，避免叠加重试。重试只重新请求失败的模型步骤，不从头运行整轮任务：残缺工具参数不执行，每次失败立即撤回该次正文与思考（包括最后一次失败），已完成的文件操作不重放。上游持续断连时仍会明确失败，保留已提交的有效上下文及工作区文件供续轮使用。修改配置或提示词后重启后端生效。

1. **单次大工具结果转存**由 DeepAgents `FilesystemMiddleware` 负责，将适用工具的长输出保存到会话 `large_tool_results/`，返回文件路径和预览。`ls/glob/grep/read_file/edit_file/write_file/delete` 不经过这条通用转存路径，另有原生结果限制、分页等处理。
2. **旧工具清理**由 `ToolHistoryMiddleware` 按完整请求的文本估值触发。达到阈值后，从旧到新处理可清理的工具结果，保留最近 `tool_results_keep` 条。正文变成 `[cleared]`、artifact 清空；工具名、调用 ID、调用/返回配对、状态以及短参数仍保留。没有按工具名称豁免，`read_file` 的旧结果也可清理。
3. 旧工具清理按预算替换有效工作上下文中的工具结果与长参数；定稿输入层将替换提交到 Graph 并随快照保存，下一轮复用清理结果。用户可见历史由 Message 与 RunEvent 保存。
4. **滚动摘要**沿用 DeepAgents 的分区、工具配对、归档和溢出恢复。被摘要前缀归档到 `conversation_history/<session_id>.md`，有效请求变成“摘要 HumanMessage + 保留的最近历史”。摘要消息带 `lc_source=summarization`；摘要模型固定关闭思考，使用同一轮模型客户端及配置的重试策略。
5. 框架把 `cutoff_index`、`cutoff_message_id`、`summary_message` 等记录到 `_summarization_event`。`stream_graph` 直接调用官方事件投影函数获得有效快照，不自行猜测摘要覆盖了多少消息。原始 Graph 状态仍保留，跨轮只存投影后的消息；下一轮恢复的列表已含摘要，无需再次加载事件并重复追加摘要。
6. `stream_graph` 消费工具开始事件记录调用，按调用 ID 用 Tutor 校验通过的回复对齐流式正文。完整回复事件只在图内传递。仅在根图消息通过工具配对校验后更新工作快照；工具批次完整归并后才发 `checkpoint`。Service 最多每两秒保存一次中间检查点，最终回答与最终快照一起提交。子代理状态不会写进 Tutor 的上下文；Tutor 只收到 `task` 的返回，子代理的工具进度进入运行事件，供界面回放。

摘要归档发生在工具历史清理之后，因此归档里可能已经是 `[cleared]`；它不是完整展示轨迹的替代品。归档失败时官方仍可能继续摘要，摘要中的历史文件指针会相应缺失。项目不会宣称此时原文已经成功归档。

### `agent.context` 参数

```text
input_budget = int(context_window × (1 - safety_ratio)) - agent.llm.max_output_tokens
```

该预算在 Tutor、Explorer、Worker 中共用；计数包括动态系统提示词、完整工具 Schema 和有效历史。Token 是中英文混合文本的本地估算，图片块和 Base64 不参与估算。每条消息的正文与协议文本成本随内部上下文快照保存，内容变化时才重新估算；裁剪按消息成本差更新。供应商实际消耗单独读取响应 usage。请求事件包含本次系统提示、工具定义和发送前消息；会话快照只统计保存的有效历史，包含本次已完成的回复。请求估值另外保存在运行记录的 `usage.request_estimate`，供应商 usage 保持独立。

文本估算在 `app/agent/tokens.py`，观测事件在 `app/agent/metrics.py`；序列化不计数。消息修改统一通过 `replace_message` 使对应成本失效，禁止原地修改已缓存的消息。框架生成的浅拷贝在摘要和输入边界通过 `reconcile_message` 识别字段替换，不重新哈希历史正文。裁剪结果通过模型输入层的状态更新提交到 Graph，并随有效上下文保存。

未来图片估算统一扩展 `estimate_image_tokens(block)`；当前返回 0，不访问图片路径、URL 或 Base64。主模型与视觉工具共用此入口，不增加额外配置或估算框架。

| 参数 | 语义 |
|---|---|
| `context_window` | 模型单次请求的总窗口，需要同时容纳输入与最大输出 |
| `safety_ratio` | 从总窗口预留给协议封装和估算误差的比例 |
| `tool_result_tokens` | 官方单次工具输出转存阈值，约按 `4 × 参数值` 个字符判断，不是精确分词结果 |
| `tool_results_keep` | 工具历史清理时至少保留的最近工具返回条数，不是对话轮数 |
| `tool_clear_ratio` | 完整有效请求超过 `input_budget × 比例` 后开始清理旧工具正文和长参数 |
| `tool_clear_min_ratio` | 一批清理争取释放的最少 Token，约为 `input_budget × 比例`；可清理结果不足时不保证达到 |
| `summary_trigger_ratio` | 完整有效请求达到 `input_budget × 比例` 后触发摘要；硬预算溢出也可触发官方恢复 |
| `summary_target_ratio` | `input_budget` 扣除当前系统及工具开销后，保留最近原始历史所用的比例；**不包含新摘要长度，也不是摘要后总输入的上限** |

例如总窗口 262144、安全比例 0.05、最大输出 131072 时，输入预算为 117964。清理比例 0.55 对应约 64880，批量清理比例 0.15 对应约 17694，摘要触发比例 0.85 对应约 100269。固定提示词和工具定义本身超过预算时，摘要无法解决，直接报错；不会删除用户当前问题来伪装成功。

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
- 提问时不再提取或写文件：小文档直接加入消息，大文档使用现有 BM25 选择有界片段。`attachments.max_extract_chars` 是本轮文档共享的预览字符预算，图片不占文档份额。
- 内部模型消息使用标准 text/image 内容块，图片块携带原件路径及 metadata。`agent.llm.image_inputs` 默认 true；`ModelInputMiddleware` 只在发请求前编码为供应商需要的图片块，转换不修改内部消息。当前轮工具续写可重复发送本轮图，下一轮恢复时历史图片先变成文字路径引用。
- 长工具轮次触发摘要并覆盖本轮提问时，仅在 Tutor 的请求副本中补回本轮原图，不自动传给 Worker 或 Explorer。工具返回的内联媒体先保存到当前会话 `.temp/tool-media/`，消息只保留路径；原生图片读取直接引用原件，不再转存一份 blob。未使用的原始 MCP artifact 不入库，工具媒体作为成品交付时由 Agent 放入 `output/`。
- `image_inputs=false` 时只发送文字与文件入口，主模型按需调用 `review`。`review` 使用全局 `agent.vision` 配置，max_concurrency 控制并发；系统不探测图片能力或静默切换模型。
- 主模型与 review 复用仅存内存的单轮编码缓存，轮次结束即清空；Base64 不写入数据库、事件或日志。
- 摘要固定关闭思考，保留已有分析与最近 12 个附件索引；索引仍带结构化元数据，连续摘要后仍可定位原件，不重新请求视觉模型。
