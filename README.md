# Mentorly

**多智能体个性化学习辅导平台**

[![React](https://img.shields.io/badge/React-19-61DAFB?logo=react&logoColor=black)](https://react.dev/)
[![TypeScript](https://img.shields.io/badge/TypeScript-5.9-3178C6?logo=typescript&logoColor=white)](https://www.typescriptlang.org/)
[![Vite](https://img.shields.io/badge/Vite-7-646CFF?logo=vite&logoColor=white)](https://vite.dev/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.135+-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![Python](https://img.shields.io/badge/Python-3.13+-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![MySQL](https://img.shields.io/badge/MySQL-8.0+-4479A1?logo=mysql&logoColor=white)](https://www.mysql.com/)

Mentorly 是一个面向高校与自主深度学习场景的全栈 AI 学习辅导平台。前端基于 **React 19 + TypeScript + Vite 7 + Tailwind CSS**，后端基于 **FastAPI + SQLModel + MySQL** 异步服务架构，内置基于 **DeepAgents / LangGraph** 编排的 `Tutor`、`Worker`、`Explorer` 多智能体引擎。

- **仓库地址**：<https://github.com/coustea/AI-Agent>
- **SSH 地址**：`git@github.com:coustea/AI-Agent.git`
- **默认分支**：`mentorly`
- **维护者**：[@coustea](https://github.com/coustea)

> [!NOTE]
> Mentorly 最初是团队协作项目，团队仓库为 [17519109773/software](https://github.com/17519109773/software)。目前多智能体 Agent 引擎由 [@coustea](https://github.com/coustea) 独立开发，后续开发与发布都在本仓库进行。

---

## 目录

- [核心特性](#核心特性)
- [系统架构](#系统架构)
- [技术栈](#技术栈)
- [目录结构](#目录结构)
- [快速开始](#快速开始)
- [配置说明](#配置说明)
- [核心 API 概览](#核心-api-概览)
- [开发与测试](#开发与测试)
- [安全与部署边界](#安全与部署边界)
- [常见问题](#常见问题)
- [相关文档](#相关文档)

---

## 核心特性

- **多智能体分工协作**：`Tutor` 负责理解学习诉求、读取学习者长期画像、拆解任务与最终验收；`Worker` 负责边界明确的编码、文档/图表/音视频产物制作与验证；`Explorer` 专注只读文件探索、长文档检索与联网查证。
- **有序多模态输入与跨轮附件记忆**：前后端统一维护有序内容块（纯文字、纯图片、纯文件及混排）；通过 `message_attachments` 位置索引与 `attachment_analyses` / `attachment_analysis_items` 分组持久化附件分析结论，并通过实读记录校验防止未读附件伪造归档。
- **预算感知的上下文治理**：组合工具结果转存（DeepAgents `FilesystemMiddleware`）、旧工具历史清理（`ToolHistoryMiddleware`）、保护本轮用户图文与工具配对的滚动摘要（`BudgetedSummary`）以及结构指纹 Token 估算缓存；会话快照全程不存 Base64，原图仅在模型请求副本中按需编码。
- **一站式产物生成与在线预览**：内置 16 项 Agent Skills（Office 文档、PPT、PDF、信息图与流程图、Kokoro 本地离线中文 TTS、HyperFrames 教学视频）及 AntV MCP 图表服务；成品统一输出至会话 `output/` 目录，前端支持 Markdown / KaTeX / Mermaid、代码、PDF、Office（DOCX/PPTX/XLSX）、图片与音视频在线预览。
- **高可靠运行与流式机制**：显式 `RunService` 运行生命周期支持后台执行、任务取消与 SSE 断线按游标续读；流式客户端具备 `finish_reason` 与工具参数完整性校验、失败正文撤回，以及由 `agent.llm.max_retries` 统一控制的模型层指数退避重试（覆盖响应头返回后的首包前断连）；前台 Shell 命令按独立 POSIX 进程组跟踪与回收，配合词法级命令预检和 `path_lock` 原子文件写入。
- **计算机专业本地知识库管线**：提供 `server/knowledge_base/` 声明式语料同步与清洗脚本，覆盖数据结构与算法、OS/计网/计组、数据库与系统设计、编程语言与工具、AI/ML 及学习路线 6 大知识域。

---

## 系统架构

```mermaid
flowchart TB
    FE["Frontend (React 19 + TypeScript + Vite 7)<br/>有序多模态编辑 · SSE 实时流式回放 · 工作区产物在线预览"]

    subgraph Backend["FastAPI Async Backend (server/app/)"]
        API["API Layer (api/)<br/>JWT 鉴权 · 统一响应信封 · REST / SSE 路由"]
        SVC["Service Layer (services/)<br/>Auth · Profile · Chat · Runs · Attachments · Inputs"]
        DATA["Data & Storage Layer<br/>repositories/ · models.py · storage/{files,documents,workspace}"]
        subgraph Engine["Independent Agent Engine (server/app/agent/)"]
            ROLES["Roles: Tutor / Worker / Explorer"]
            HARNESS["Harness: Context Budget · Token Cache · Tool Guardrails · Media"]
            RUNTIME["Runtime: ReasoningChatOpenAI · Stream Graph · AsyncLocalShellBackend"]
            TOOLS["Tools & Skills: Attachments · Vision Review · Tavily · AntV MCP · 16 Skills"]
            ROLES --> HARNESS --> RUNTIME --> TOOLS
        end
    end

    DB[("MySQL 8.0+<br/>业务实体 · 运行事件 · 上下文快照")]
    WS[("Local Session Workspace<br/>attachments/ · .temp/ · output/ · /memory/AGENTS.md")]

    FE <-->|"REST & SSE (/api/v1)"| API
    API --> SVC
    SVC --> DATA
    SVC -->|"stream_run / RunOutcome"| ROLES
    DATA <--> DB
    DATA <--> WS
    RUNTIME <--> WS
```

### 分层与解耦原则

- **业务分层**：普通业务遵循 `api/routes/` → `services/` → `repositories/chat.py` / `models.py`；共享基础设施收口在 `core/`，HTTP DTO 在 `schemas/`，磁盘解析、BM25 文档检索与工作区原子文件操作在 `storage/`。
- **独立 Agent 引擎边界**：`server/app/agent/`（`runtime/`、`harness/`、`roles/`、`tools/`、`prompts/`）**不导入** `api`、`schemas`、`services`、`repositories`、`models` 或 `core/database`。服务层负责准备消息、权限边界与运行记录，调用 Agent 引擎后在统一收尾事务中持久化回复、附件分析与上下文快照。
- **显式角色装配**：`Tutor`、`Worker`、`Explorer` 在各自模块中独立显式装配工具与中间件。

### 多智能体角色分工

| 角色 | 文件位置 | 挂载范围与工具权限 | 核心职责 |
| :--- | :--- | :--- | :--- |
| **Tutor** | `server/app/agent/roles/tutor.py` | 会话工作区、只读附件/技能、长期画像 `/memory/AGENTS.md`、联网/文档/附件/视觉与委派工具 | 需求澄清、学习规划、任务拆解、委派子代理与最终质量验收 |
| **Worker** | `server/app/agent/roles/worker.py` | 会话工作区、只读附件/技能、Shell/文件写工具、MCP 与视觉工具（不挂载长期画像） | 在明确边界内执行编码、文档/PPT/图表/视频模块制作与校验 |
| **Explorer** | `server/app/agent/roles/explorer.py` | 仅只读文件工具（`ls`/`read_file`/`glob`/`grep`）、文档/附件查询与联网检索 | 源码调研、长文档检索、外部事实查证与结构化信息汇总 |

### 核心数据表（`server/app/models.py`）

| 表 / 模型 | 用途说明 |
| :--- | :--- |
| `User` / `LearnerProfile` | 用户账号、学习者画像配置（并与 `/memory/AGENTS.md` 同步） |
| `Conversation` / `Message` | 会话元数据、工作上下文快照（`context_messages`）、重生成输入快照（`input_context`）及有序多模态可见消息 |
| `AgentRun` / `RunEvent` | 后台运行状态、消耗统计、错误信息与可供 SSE 游标续读的过程事件 |
| `Attachment` / `MessageAttachment` | 去重附件原件与正文提取索引、消息级不可变附件发送位置投影 |
| `AttachmentAnalysis` / `AttachmentAnalysisItem` | 附件分析分组与明细关联，支持跨轮次与多附件交叉分析回溯 |

---

## 技术栈

| 层次 | 主要技术与依赖 |
| :--- | :--- |
| **前端** | React 19、TypeScript 5.9、Vite 7、Tailwind CSS 4、Radix UI、Streamdown（Markdown / KaTeX / Mermaid / Code）、CodeMirror、`@file-viewer/react`（Office 离线预览）、`@embedpdf/viewer-react`、`@libmedia/avplayer-ui`、Vitest |
| **后端** | Python 3.13+、FastAPI、Uvicorn、SQLModel、SQLAlchemy Async、`aiomysql`、PyJWT、Passlib (bcrypt)、Loguru、PyYAML、uv |
| **Agent 引擎** | DeepAgents、LangGraph、LangChain Core / OpenAI / MCP、Tavily Search、`@antv/mcp-server-chart` |
| **数据库与存储** | MySQL 8.0+（UTC `DATETIME(6)` + JSON 内容块），按用户与会话隔离的本地文件工作区 |
| **文档与多模态工具链** | PyMuPDF、python-docx、python-pptx、openpyxl、Pillow、Playwright Chromium、LibreOffice (`soffice`)、Poppler (`pdftoppm` / `pdftotext`)、qpdf、Pandoc、FFmpeg / ffprobe、Kokoro-82M-v1.1-zh（本地离线 TTS）、HyperFrames |

---

## 目录结构

```text
.
├── src/                        # React 19 + TypeScript 前端应用
│   ├── components/             # 认证、聊天、有序多模态输入、工作区产物预览、画像抽屉与基础 UI
│   ├── hooks/                  # useChat（会话/草稿/SSE）、useAuth、useTheme、useToolbarFocus
│   ├── lib/                    # API 客户端、SSE 解析、消息内容块序列化与前端单测
│   └── types/                  # 前后端 API 类型定义
├── server/                     # FastAPI + DeepAgents 后端服务
│   ├── app/
│   │   ├── main.py             # 应用入口：lifespan、CORS/JWT 中间件、异常处理与路由挂载
│   │   ├── models.py           # SQLModel 数据库表定义（单一事实源）
│   │   ├── core/               # 强类型配置（config.yaml）、异步数据库、脱敏日志、JWT 安全
│   │   ├── api/                # /healthz、/readyz、/api/v1 路由、共享依赖与统一响应信封
│   │   ├── schemas/            # HTTP 请求与响应 DTO
│   │   ├── services/           # 认证、画像、会话、运行生命周期（runs.py）、附件与输入拼装
│   │   ├── repositories/       # 会话、消息、附件位置投影与分析分组查询
│   │   ├── storage/            # 附件解析存储、BM25 文档检索、工作区路径校验与原子文件锁
│   │   └── agent/              # 独立多智能体引擎（runtime / harness / roles / tools / prompts）
│   ├── .agents/skills/         # 16 项内置 Agent 技能（docx/pptx/xlsx/pdf/图表/TTS/视频等）
│   ├── config/mcp.json         # MCP Server 声明配置（默认 AntV 图表服务）
│   ├── knowledge_base/         # 计算机专业 6 大知识域语料同步与清洗脚本
│   ├── scripts/                # 上下文基准测试（bench_context.py）与端到端评测（eval_agent.py）
│   ├── tests/                  # Pytest 后端单测与护栏测试套件
│   ├── config.yaml             # 后端主配置文件（不使用 .env）
│   ├── reset_chat.py           # 开发库聊天与附件表重建工具
│   ├── docker-compose.yml      # MySQL 8.4 本地开发容器编排
│   └── pyproject.toml          # 后端 Python 依赖与 Pytest 配置
├── script/
│   └── install_system_deps.sh  # macOS / Ubuntu 外部依赖一键安装脚本
├── vite.config.ts              # Vite 开发代理（/api、/healthz、/readyz -> :9999）与构建配置
├── package.json                # 前端依赖与脚本
└── AGENTS.md                   # 项目架构约束与开发规范
```

---

## 快速开始

### 1. 环境准备

部署前请确认本机已具备以下基础环境（支持 macOS 及 Ubuntu 22.04+）：

| 依赖 | 版本要求 | 说明 |
| :--- | :--- | :--- |
| Python | ≥ 3.13 | 后端服务与技能脚本运行环境 |
| uv | 最新版 | 后端依赖与虚拟环境管理（<https://docs.astral.sh/uv/>） |
| Node.js / npm / npx | ≥ 22 | 前端构建、PPT/视频产物脚本与 MCP Server |
| MySQL | ≥ 8.0 | 业务数据库（可直接使用 `server/docker-compose.yml` 启动 MySQL 8.4） |
| git / curl | 系统自带 | 拉取代码、依赖与本地模型/知识库 |

### 2. 克隆仓库

```bash
git clone https://github.com/coustea/AI-Agent.git
cd AI-Agent
```

> 仓库默认分支为 `mentorly`。

### 3. 安装依赖与外部工具链

所有产物生成所需的系统工具（FFmpeg、LibreOffice、Poppler、qpdf、Pandoc、Cairo、中文字体）、后端虚拟环境、Kokoro 离线语音模型、Playwright Chromium、AntV MCP 缓存、HyperFrames CLI 及前端依赖均需在**启动服务前**安装完成。

在仓库根目录执行一键安装脚本（**无需传参，请勿使用 `sudo` 运行整个脚本**，脚本会在安装系统包时按需提权）：

```bash
bash script/install_system_deps.sh
```

若仅需进行基础前后端联调（不运行音视频/Office 产物技能），也可手动安装核心依赖：

```bash
# 前端依赖（仓库根目录）
npm ci

# 后端依赖（server/ 目录）
cd server
uv sync --locked --inexact
```

### 4. 配置后端与数据库

后端统一读取 [`server/config.yaml`](server/config.yaml)（不使用 `.env`）。请在启动前填写数据库连接、JWT 密钥以及主模型 / 视觉模型接口（示例见下文[配置说明](#配置说明)）。

如需快速启动本地开发用 MySQL 8.4 容器：

```bash
cd server
docker compose up -d mysql
```

> 首次启动后端时，`init_db()` 会自动执行 `SQLModel.metadata.create_all` 创建缺失表，但**不会自动迁移已存在表的结构变更**。开发阶段修改表结构后，请先停止后端并重建数据库，或使用 `uv run --no-sync python reset_chat.py --apply` 重建聊天与附件相关表（保留用户与学习者画像）。

### 5. 启动开发服务

| 服务 | 默认端口 | 说明 |
| :--- | :---: | :--- |
| FastAPI 后端 | `9999` | 单进程启动，禁用自动重载与文件监听 |
| Vite 前端开发服务器 | `5173` | 自动代理 `/api`、`/healthz`、`/readyz` 到 `http://127.0.0.1:9999`（可通过 `VITE_API_TARGET` 覆盖） |

**启动后端**：

```bash
cd server
uv run --no-sync python -m app.main
```

> 推荐使用 `uv run --no-sync` 或 `server/.venv/bin/python -m app.main`，避免默认 `uv sync` 清理安装脚本补充的锁文件外依赖（如 `skia-pathops`、`uharfbuzz`、`cairosvg` 等）。

**启动前端**（另开终端，仓库根目录）：

```bash
npm run dev
```

启动完成后可访问：
- Web 应用：<http://localhost:5173>
- 后端 Swagger 文档：<http://127.0.0.1:9999/docs>
- 健康检查：<http://127.0.0.1:9999/healthz>、`/readyz`

### 6. 安装后环境验收（可选）

验证音视频与产物生成链路依赖是否齐全（输出 `ok: true` 表示全部就绪）：

```bash
cd server
"$PWD/.venv/bin/python" .agents/skills/media-use/scripts/media-preflight.py --pretty
```

复核系统命令是否在服务进程的 `PATH` 中：

```bash
for cmd in zip curl ffmpeg ffprobe soffice pdftoppm pdftotext qpdf pandoc; do
  printf '%-12s ' "$cmd"; command -v "$cmd" || echo '缺失'
done
```

---

## 配置说明

后端配置由 [`server/app/core/config.py`](server/app/core/config.py) 强类型加载并校验（`AgentSection` 禁止未声明字段；`base_url` 填至 `/v1` 基础路径，**不要**拼接 `/chat/completions`）。

### `server/config.yaml` 配置结构示例

```yaml
app:
  name: Mentorly
  host: 127.0.0.1
  port: 9999

database:
  url: mysql+aiomysql://<user>:<password>@127.0.0.1:3306/agent?charset=utf8mb4
  echo: false
  pool_size: 20
  max_overflow: 30
  pool_recycle: 1800

jwt:
  secret_key: <replace-with-random-secret>
  algorithm: HS256
  expire_days: 7

agent:
  tutor_mcp_tools: []
  llm:
    provider: nvidia            # 支持 nvidia / deepseek / minimax / openai / dashscope / llamacpp / openai_compatible
    base_url: https://api.example.com/v1
    api_key: <your-llm-api-key>
    model: <your-model-id>
    image_inputs: true          # true 原生多模态；false 纯文本；auto 读取模型画像，未知按 false
    temperature: 0.2
    top_p: 0.95
    reasoning_effort: high      # 可选：minimal / low / medium / high / xhigh / max，按厂商协议自动映射
    max_output_tokens: 8192
    timeout: 300.0
    max_retries: 8              # 模型层统一重试次数（总尝试数 = 1 + max_retries，0 表示关闭）；主对话、摘要与视觉共用
  vision:                       # 独立视觉审核模型（可选；填则三项必填，不填则全留空）
    provider: nvidia            # 与 llm 共用跨厂商协议适配层
    base_url: https://api.example.com/v1
    api_key: <your-vision-api-key>
    model: <your-vision-model-id>
    enable_thinking: false      # 默认关闭思考，避免耗尽视觉输出上限
    max_output_tokens: 4096
    timeout: 120.0
    max_concurrency: 3
  execution:
    max_model_calls: 200
    subagent_max_model_calls: 40
    max_concurrency: 6
    shell_timeout: 7200
  context:
    context_window: 204800
    summary_trigger_ratio: 0.80
    tool_results_keep: 3
    image_history_keep: 2      # 跨轮额外保留的最近历史用户图片数量；当前提问图片优先保留

search:
  api_key: ""                   # Tavily API Key，留空则禁用联网检索
  max_results: 5

attachments:
  max_bytes: 10485760           # 单附件大小上限（默认 10 MB）
  max_extract_chars: 24000      # 单轮文档预览共享字符预算
  max_per_message: 5

paths:
  workspace: workspace
  skills: .agents/skills
  logs: logs
  knowledge_base: knowledge_base

logging:
  level: INFO
  rotation: "00:00"
  retention: 7 days
```

> **上下文输入预算公式**：`input_budget = int(context_window * 0.95) - agent.llm.max_output_tokens`（内置 5% 协议与估算误差缓冲）。达到 `summary_trigger_ratio` 时先清空除最近 `tool_results_keep` 条外的旧工具结果，若仍超限则触发滚动摘要并自动保留 `summary_trigger_ratio * 0.5` 的近期可用历史。

### MCP 与前端代理配置

- **MCP 服务**：在 [`server/config/mcp.json`](server/config/mcp.json) 声明，默认启用 `@antv/mcp-server-chart@0.9.10`（stdio 模式）。
- **前端代理**：开发环境下可在运行 `npm run dev` 前通过 `VITE_API_TARGET=http://<host>:<port>` 指向自定义后端地址。

---

## 核心 API 概览

所有 JSON 接口均遵循统一响应信封 `{"code": 0, "message": "ok", "data": ...}`（失败时 `code` 为 HTTP 状态码 × 100），原生 SSE 与文件下载除外。除健康探针与注册/登录外，均需在请求头携带 `Authorization: Bearer <JWT>`。

| 模块 | 方法与路由 | 说明 |
| :--- | :--- | :--- |
| **健康探针** | `GET /healthz`<br>`GET /readyz` | 服务存活检查与 MySQL 数据库就绪探测 |
| **认证与账号** | `POST /api/v1/auth/register`<br>`POST /api/v1/auth/login`<br>`GET /api/v1/profile` | 用户注册、登录签发 JWT 与获取当前账号信息 |
| **学习者画像** | `GET /api/v1/learner-profile`<br>`PUT /api/v1/learner-profile` | 查询/更新学习者画像并同步用户 `/memory/AGENTS.md` |
| **会话与历史** | `POST /api/v1/conversations`<br>`GET /api/v1/conversations`<br>`PATCH /api/v1/conversations/{conversation_id}`<br>`DELETE /api/v1/conversations/{conversation_id}`<br>`GET /api/v1/conversations/{conversation_id}/messages` | 会话增删改查与按序返回多模态历史消息 |
| **运行与流式输出** | `POST /api/v1/conversations/{conversation_id}/runs`<br>`GET /api/v1/runs/{run_id}`<br>`POST /api/v1/runs/{run_id}/cancel`<br>`GET /api/v1/runs/{run_id}/events`<br>`GET /api/v1/runs/stream` | 发起提问或重生成、查询运行状态、取消后台任务及 SSE 事件流/断线续读 |
| **多模态附件** | `POST /api/v1/attachments`<br>`POST /api/v1/attachments/lookup`<br>`GET /api/v1/attachments/{attachment_id}/download` | 附件上传与去重解析、按哈希检索已有附件及原件下载 |
| **工作区产物** | `GET /api/v1/conversations/{conversation_id}/outputs`<br>`GET /api/v1/conversations/{conversation_id}/outputs/{file_path}` | 列出并获取会话 `output/` 目录下的最终产物文件 |

---

## 开发与测试

### 日常开发命令

```bash
# 前端（仓库根目录）
npm run typecheck     # TypeScript 类型检查
npm test              # 运行 Vitest 单元测试
npm run build         # 生产构建（tsc -b && vite build）

# 后端（server/ 目录）
cd server
uv run --no-sync pytest -q       # 运行后端测试套件
uv run --no-sync pytest -x       # 遇到首个失败即停止
```

### 上下文基准与 Agent 评测脚本

项目内置独立的验证与评测脚本（位于 `server/scripts/`，调用 `bench_context.py` 与 `eval_agent.py` 会消耗配置的真实 LLM API 额度）：

```bash
cd server

# 1. 确定性护栏、并发锁与进程组回收回归（零 LLM 消耗）
uv run --no-sync pytest tests/test_agent_guardrails.py -v

# 2. 长上下文压缩、零 Base64 快照与结构指纹缓存基准
uv run --no-sync python scripts/bench_context.py

# 3. 端到端多场景任务评测（支持 --concurrency 与 --cases 参数）
uv run --no-sync python scripts/eval_agent.py --concurrency 4
```

### 本地计算机知识库同步（可选）

```bash
cd server
uv run --no-sync python knowledge_base/sync.py --dry-run   # 预览拉取与清洗计划
uv run --no-sync python knowledge_base/sync.py             # 同步并清洗 6 大知识域语料
```

### 开发与提交规范

- **架构与代码风格**：遵循 [`AGENTS.md`](AGENTS.md) 中的分层约束；前端使用 React 19 函数式组件 + TypeScript（2 空格缩进），后端使用 4 空格缩进、完整类型注解与精炼中文单行 docstring，所有工具函数直接导入全局 `settings` 而不作为参数透传。
- **配置安全**：切勿将真实的模型 API Key、数据库生产密码或 JWT 密钥提交至 Git 仓库。
- **Commit 约定**：采用简短的 Conventional Commits 前缀（`feat:`、`fix:`、`refactor:`、`docs:`、`test:` 等），保持单次提交聚焦。

---

## 安全与部署边界

- **Shell 执行隔离边界**：后端通过 `AsyncLocalShellBackend`（基于 `LocalShellBackend(inherit_env=True)`）与 `ProcessTracker` 实现词法级高危命令预检及独立 POSIX 进程组回收，但**不提供操作系统级安全沙箱**（无独立容器、网络或文件系统内核隔离）。在面向不可信用户或多租户生产部署前，请务必在外部接入容器或 MicroVM 等真实隔离环境。
- **依赖预装与离线语音**：Agent 执行任务期间不会现场安装系统依赖或下载模型；Kokoro TTS 强制 `HF_HUB_OFFLINE=1` 本地离线运行，部署前请确保模型权重、浏览器、字体与系统命令行工具已安装在后端服务账户可读的稳定路径下。

---

## 常见问题

| 现象 | 排查与处理 |
| :--- | :--- |
| 前端请求 `/api/*` 返回 `500` | 检查后端是否已在 `127.0.0.1:9999` 正常启动，以及是否与 `vite.config.ts` 中的 `VITE_API_TARGET` 一致 |
| 启动后端提示 `base_url` 校验失败 | 确保 `server/config.yaml` 中的 `base_url` 不包含末尾 `/chat/completions`，仅填至 `/v1` 基础路径 |
| Kokoro 提示模型文件缺失 | 重新执行 `bash script/install_system_deps.sh`，或按 [`server/README.md`](server/README.md#4-kokoro-tts-配置) 下载权重至 `server/models/kokoro/` |
| 中英混合 TTS 提示缺少 `en_core_web_sm` | 在 `server/` 目录执行 `uv sync --locked --inexact` |
| 视频渲染或检查失败 | 执行 `npx --yes hyperframes doctor` 确认 Node ≥ 22、FFmpeg 与 Chromium 可用 |
| macOS 提示找不到 `soffice` | 安装 LibreOffice 并将 `/Applications/LibreOffice.app/Contents/MacOS` 加入服务进程 `PATH` |
| PDF / PPT 导出中文乱码 | 安装 Noto Sans CJK 等中文字体并重启后端服务 |

---

## 相关文档

- 后端架构详情、外部依赖手动安装、PATH 规则与多模态上下文链路：[`server/README.md`](server/README.md)
- 计算机专业本地知识库数据源与清洗规范：[`server/knowledge_base/README.md`](server/knowledge_base/README.md)
- 内置 Agent 技能目录说明：[`server/.agents/skills/README.md`](server/.agents/skills/README.md)
- 项目架构约束与开发规范：[`AGENTS.md`](AGENTS.md)
