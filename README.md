# Mentorly · 多智能体个性化学习辅导平台

Mentorly 是一个面向高校与深度学习场景的 AI 个性化学习辅导平台。前端采用 **React 19 + TypeScript + Vite 7 + Tailwind CSS**，后端采用 **FastAPI + SQLModel + MySQL** 异步服务架构，内置基于 **DeepAgents / LangGraph** 编排的 `Tutor`、`Worker`、`Explorer` 多智能体引擎。

系统支持有序多模态输入、跨轮附件记忆与防幻觉溯源、预算感知的上下文治理与零 Base64 快照持久化、POSIX 进程组沙箱与确定性安全护栏，并能结合 Skills、MCP、本地离线 TTS（Kokoro）与 HyperFrames 视频渲染，将 PPT、文档、图表、代码和教学视频等成品直接写入会话工作区供前端在线预览。

---

## 目录

- [核心特性](#核心特性)
- [系统架构](#系统架构)
- [技术栈](#技术栈)
- [工程与效果实测数据](#工程与效果实测数据)
- [目录结构](#目录结构)
- [快速开始](#快速开始)
- [外部依赖与产物生成环境](#外部依赖与产物生成环境)
- [核心 API 概览](#核心-api-概览)
- [测试与评测复现](#测试与评测复现)
- [常见问题](#常见问题)
- [相关文档](#相关文档)

---

## 核心特性

- **多智能体协同分工**：`Tutor` 负责需求理解、学习者长期画像读取、任务拆解与最终验收；`Worker` 负责明确边界内的编码、文件生成与验证；`Explorer` 专注只读源码/文档检索与联网查证。各角色在独立模块中显式装配工具与中间件。
- **有序多模态输入与附件记忆**：前后端统一维护有序多模态内容块（纯文、纯图、纯文件及混排）；数据库通过 `message_attachments` 位置索引与 `attachment_analyses` / `attachment_analysis_items` 持久化分析分组，跨多轮滚动摘要与服务重启后仍可精准回溯原件与历史结论。
- **防幻觉附件溯源校验**：`ModelResponseMiddleware` 基于本轮真实读取记录（`read_file` / `grep` / `search_document` / `review` / 原生图片编码）校验回复末尾的 `<attachment_analyses>` 结构化标注，拒绝任何未实读附件的伪造归档。
- **预算感知上下文治理与零 Base64 快照**：通过 `ToolHistoryMiddleware`（旧工具结果清理）、`BudgetedSummary`（保护本轮用户图文与工具配对的滚动摘要）以及 O(1) 结构指纹 Token 缓存实现长会话稳定控本；工作上下文快照全链路零 Base64 存储，原图仅在模型请求副本中按需临时编码。
- **确定性安全护栏与进程组沙箱**：通过 `AsyncLocalShellBackend` + `ProcessTracker` 为每轮命令分配独立 POSIX 进程组，超时、取消或停服时精准回收整组进程树；配套词法级 `ShellGuardMiddleware` 与并发写冲突拦截器 `FileMutationMiddleware`（含 `path_lock` 串行提交与取消保护的原子写盘）。
- **一站式产物工作区与预览**：支持在会话工作区 `output/` 生成并在线预览 Markdown、代码、Mermaid、Office（DOCX/PPTX/XLSX）、PDF、图片以及带本地 Kokoro 离线配音和同步字幕的 HyperFrames 教学视频（MP4）。
- **计算机专业本地知识库**：内置 `server/knowledge_base/` 声明式语料同步与清洗管线，覆盖数据结构与算法、OS/计网/计组、数据库与系统设计、编程语言与工具、AI/ML 及学习路线 6 大知识域。

---

## 系统架构

```mermaid
flowchart TB
    FE["Frontend (React 19 + Vite + Tailwind)<br/>有序多模态编辑 · SSE 实时回放 · 产物在线预览"]

    subgraph Backend["FastAPI Async Backend (server/app/)"]
        API["API Layer (api/)<br/>JWT 认证 · 统一响应信封 · HTTP/SSE 路由"]
        SVC["Service Layer (services/)<br/>ChatService · RunService · AttachmentService · Inputs"]
        REPO["Data & Storage Layer<br/>repositories/ · models.py · storage/{files,documents,workspace}"]
        subgraph Engine["Independent Agent Engine (server/app/agent/)"]
            ROLES["Roles: Tutor / Worker / Explorer"]
            HARNESS["Harness: Context Governance · Zero-Base64 Snapshot · Security Guardrails"]
            RUNTIME["Runtime: ReasoningChatOpenAI · Stream Graph · AsyncLocalShellBackend + ProcessTracker"]
            TOOLS["Tools & Skills: Attachments · Vision Review · Tavily · AntV MCP · Kokoro TTS · HyperFrames"]
            ROLES --> HARNESS --> RUNTIME --> TOOLS
        end
    end

    DB[("MySQL 8.0+<br/>conversations · messages · runs · attachments")]
    WS[("Session Workspace & Memory<br/>attachments/ · .temp/ · output/ · /memory/AGENTS.md")]

    FE <-->|"REST API & SSE"| API
    API --> SVC
    SVC --> REPO
    SVC -->|"stream_run / RunOutcome"| ROLES
    REPO <--> DB
    REPO <--> WS
    RUNTIME <--> WS
```

### 分层与解耦原则

- **普通业务分层**：`api/routes/` → `services/` → `repositories/chat.py` / `models.py`；公共基础设施位于 `core/`（配置、异步数据库、脱敏日志、JWT），磁盘与文档检索位于 `storage/`，HTTP DTO 位于 `schemas/`。
- **独立 Agent 引擎边界**：`server/app/agent/`（`runtime/`、`harness/`、`roles/`、`tools/`、`prompts/`）**严禁**导入 `api`、`schemas`、`services`、`repositories`、`models` 或 `core/database`。服务层负责准备消息、授权路径与权限，调用 Agent 流式引擎后在同一收尾事务内原子落库回答、附件分析与上下文快照。

### 多智能体角色分工

| 角色 | 挂载范围 | 核心职责 |
| :--- | :--- | :--- |
| **Tutor** | 会话工作区、只读附件/技能、用户长期画像 `/memory/AGENTS.md` | 理解学习诉求、制定学习/制作计划、委派子代理、集成与最终验收 |
| **Worker** | 会话工作区、只读附件/技能（不挂载长期画像） | 在明确边界内执行编码、文档/PPT/视频模块构建与验证 |
| **Explorer** | 只读文件与检索工具（`ls`/`read_file`/`glob`/`grep`、文档与联网检索） | 源码调研、长文档检索、外部事实查证与信息归纳 |

---

## 技术栈

| 层次 | 核心技术 |
| :--- | :--- |
| **前端** | React 19, TypeScript 5.9, Vite 7, Tailwind CSS 4, Streamdown (Markdown/KaTeX/Mermaid), CodeMirror, `@file-viewer/react`, `@embedpdf/viewer-react`, Vitest |
| **后端** | Python 3.13+, FastAPI, SQLModel, SQLAlchemy Async, `aiomysql`, PyJWT, Loguru, uv |
| **Agent 引擎** | DeepAgents, LangGraph, LangChain Core / OpenAI, MCP (`@antv/mcp-server-chart`), Tavily Search |
| **数据库与存储** | MySQL 8.0+（UTC `DATETIME(6)` + JSON 内容块），本地会话隔离工作区 |
| **文档与多模态工具链** | PyMuPDF, python-docx, python-pptx, openpyxl, Pillow, Playwright, LibreOffice (`soffice`), Poppler, Pandoc, FFmpeg, Kokoro-82M-v1.1-zh（本地离线 TTS）, HyperFrames |

---

## 工程与效果实测数据

项目内置三阶段自动化验证与量化评测套件（零 Token 确定性回归、真实 LLM 上下文基准、真实 LLM 20 用例端到端评测），以下均为实际运行脚本产出的可复现结果：

### 阶段一：确定性安全护栏与进程组沙箱（零 Token 消耗）

| 验证项 | 测试规模与覆盖场景 | 实测结果 |
| :--- | :--- | :--- |
| **POSIX 进程组防泄漏**（`AsyncLocalShellBackend` + `ProcessTracker`） | 超时终止、协程取消（`CancelledError`）、提前退出孤儿后代进程回收 | **0 孤儿进程残留**，`ProcessTracker` 残留登记为 0 |
| **Shell 词法级安全预检**（`ShellGuardMiddleware`） | 19 条高危命令（提权、删根/家目录、格式化、fork 炸弹、写块设备等）+ 12 条易误判合法命令 | 高危拦截率 **100%（19/19）**，合法命令误拦率 **0%（0/12）** |
| **并发文件写冲突拦截与原子提交**（`FileMutationMiddleware` + `path_lock`） | 同响应冲突写（含规范路径/软链接别名）6 组、16 协程并发串行写入、中途取消原子收尾 | 冲突拦截率 **100%（6/6）**，并发写峰值 `1`（0 丢失、0 半截文件） |
| **防幻觉附件溯源校验**（`ModelResponseMiddleware`） | 单未读文档、单未读图片、多附件混入 1 个未读附件，及 5 类真实读取通道放行验证 | 未读附件伪造拦截率 **100%（3/3）**，实读附件 100% 正常归档 |

### 阶段二：上下文治理与零 Base64 快照基准（12 轮高校长会话，真实 LLM 触发摘要）

| 量化指标 | 优化前（原始基线） | 优化后（治理后） | 实测收益 |
| :--- | :---: | :---: | :---: |
| **请求估算 Token 降幅**（`ToolHistoryMiddleware` + `BudgetedSummary`） | `71,933` tokens | `16,180` tokens | **下降 77.51%** |
| **持久化快照 JSON 体积降幅**（`build_snapshot` 零 Base64 归一化） | `2,557,711 B`（2.44 MB） | `108,479 B`（105.94 KB） | **下降 95.76%** |
| **O(1) 结构指纹 Token 缓存加速**（10 轮增量估值 × 50 次均值） | `24.3591 ms` | `3.4849 ms` | **耗时下降 85.69%（6.99× 提速）** |

### 阶段三：高压缩压力下端到端 20 用例评测（确定性规则 + LLM-as-a-Judge）

> 评测在紧缩上下文预算（`context_window=30,000`、`input_budget=24,404`、`tool_clear_ratio=0.58`、`summary_trigger_ratio=0.78`）下强制触发实时压缩，主模型为 `spark-x2.6`，视觉模型为 `minimaxai/minimax-m3.1-flash`，完整逐案日志见 [`server/scripts/eval_report.json`](server/scripts/eval_report.json)。

| 指标 | 实测结果 |
| :--- | :--- |
| **核心任务完成率**（确定性校验 ∩ LLM-as-a-Judge 双通过） | **80.0%（16 / 20）** |
| **分场景通过率** | 长文档多轮追问 **71.43%（5/7）** · 多模态联合分析 **83.33%（5/6）** · 复杂任务拆解与产物生成 **85.71%（6/7）** |
| **上下文压缩触发覆盖** | **20 / 20** 用例全部真实触发滚动摘要（共 65 次摘要调用） |
| **运行与缓存效率** | 34 轮对话 / 208 次模型调用（均值 **6.12 次/轮**），总消耗 `1,934,558` tokens，**Prompt Cache 命中率 71.40%**（`1,301,056 / 1,822,214`） |

---

## 目录结构

```text
.
├── src/                        # React 19 + TypeScript 前端应用
│   ├── components/             # 聊天、多模态输入器、工作区产物预览、画像抽屉与基础 UI
│   ├── hooks/                  # useChat（SSE 与有序多模态草稿）、useAuth、useTheme
│   ├── lib/                    # API 客户端、SSE 解析、消息内容块序列化与单元测试
│   └── types/                  # 前后端共享 API 类型定义
├── server/                     # FastAPI + DeepAgents 后端服务
│   ├── app/
│   │   ├── main.py             # 应用入口：lifespan、CORS/JWT 中间件、异常与路由挂载
│   │   ├── core/               # 配置加载（config.yaml）、异步数据库、日志与 JWT 安全
│   │   ├── api/                # /healthz、/readyz、/api/v1 路由与统一响应信封
│   │   ├── services/           # 认证、画像、会话、运行生命周期（runs.py）与附件服务
│   │   ├── repositories/       # 会话、消息、附件位置投影与分析分组查询
│   │   ├── storage/            # 附件解析存储、BM25 文档检索与工作区原子文件锁
│   │   ├── models.py           # SQLModel 数据库表定义（单一事实源）
│   │   └── agent/              # 独立多智能体引擎（runtime / harness / roles / tools / prompts）
│   ├── .agents/skills/         # 内置 Agent 技能（PPT、DOCX、XLSX、PDF、图表、TTS、视频等）
│   ├── knowledge_base/         # 计算机专业 6 大知识域语料同步与清洗管线
│   ├── scripts/                # 上下文基准脚本、20 用例端到端评测脚本及实测报告
│   ├── tests/                  # Pytest 后端单测与护栏回归套件
│   ├── config.yaml             # 后端核心配置文件（不使用 .env）
│   └── docker-compose.yml      # MySQL 8.4 本地开发容器编排
├── script/
│   └── install_system_deps.sh  # macOS / Debian / Ubuntu / Fedora 一键外部依赖安装脚本
└── README.md
```

---

## 快速开始

### 1. 基础运行时（需提前安装）

以下基础运行时需由部署者提前就绪：

| 运行时 | 版本要求 | 用途 |
| :--- | :--- | :--- |
| Python | ≥ 3.13 | 后端服务与技能脚本 |
| uv | 最新版 | 后端依赖与虚拟环境管理（<https://docs.astral.sh/uv/>） |
| Node.js / npm / npx | ≥ 22 | 前端构建、HyperFrames CLI 与 MCP Server |
| MySQL | ≥ 8.0 | 业务数据库（也可用 `server/docker-compose.yml` 启动 MySQL 8.4） |
| git / curl | 系统自带 | 依赖安装与知识库/模型拉取 |

### 2. 一键安装外部依赖与运行时包

所有 Agent 产物生成所需的系统库、Python 包、Kokoro 离线语音模型、HyperFrames CLI 与 Chromium 必须在**启动服务前**安装完成（Agent 执行任务期间不安装依赖、不下载模型）。

在仓库根目录执行（支持 macOS、Debian/Ubuntu、Fedora，**不要**使用 `sudo` 运行整个脚本）：

```bash
bash script/install_system_deps.sh
```

安装前端依赖：

```bash
npm ci
```

### 3. 配置后端与数据库

后端统一读取 [`server/config.yaml`](server/config.yaml)（不使用 `.env`）。启动前请确认以下关键配置项已正确填写：

- `database.url`：异步 MySQL 连接串（`mysql+aiomysql://...`）
- `jwt.secret_key`：JWT 签名密钥
- `agent.llm` / `agent.vision`：主模型与视觉模型的 OpenAI 兼容端点、模型名与密钥
- `search`（可选）：Tavily 联网检索配置

启动本地 MySQL 容器（如未自建数据库）：

```bash
cd server
docker compose up -d mysql
```

> 首次启动后端时，`init_db()` 会自动执行 `SQLModel.metadata.create_all` 创建缺失表（但不自动迁移已存在表结构）。开发环境如需按最新表结构重建聊天与附件相关表，可在停止后端后执行 `uv run --no-sync python reset_chat.py --apply`。

### 4. 启动服务

**启动后端（端口 `9999`）**：

```bash
cd server
uv run --no-sync python -m app.main
```

> 请使用 `uv run --no-sync` 或 `server/.venv/bin/python -m app.main` 启动，避免默认同步移除 `ppt-master` 等锁文件外补充依赖；后端采用单进程启动并禁用文件重载。

**启动前端（端口 `5173`，自动代理 `/api`、`/healthz`、`/readyz` 到 `127.0.0.1:9999`）**：

```bash
npm run dev
```

服务就绪后可访问：
- 前端界面：<http://localhost:5173>
- 后端 Swagger UI：<http://127.0.0.1:9999/docs>
- 健康检查：<http://127.0.0.1:9999/healthz>、`/readyz`

### 5. 安装后环境验收

运行内置音视频与产物能力探针（返回 `ok: true` 表示全部外部能力就绪）：

```bash
cd server
"$PWD/.venv/bin/python" .agents/skills/media-use/scripts/media-preflight.py --pretty
```

复核关键系统命令：

```bash
for cmd in zip curl ffmpeg ffprobe soffice pdftoppm pdftotext qpdf pandoc; do
  printf '%-12s ' "$cmd"; command -v "$cmd" || echo '缺失'
done
```

---

## 外部依赖与产物生成环境

`script/install_system_deps.sh` 会自动补齐以下全部外部依赖（详细手动安装步骤、PATH 规则与部署边界参见 [`server/README.md`](server/README.md)）：

| 能力领域 | 依赖组件 | 安装 / 来源 |
| :--- | :--- | :--- |
| 音视频转码与校验 | `ffmpeg`、`ffprobe` | Homebrew / apt |
| Office 转 PDF / 公式重算 | `soffice`（LibreOffice） | Homebrew Cask / apt |
| PDF 处理与格式转换 | `pdftoppm`、`pdftotext`、`qpdf`、`pandoc` | Poppler、qpdf、pandoc |
| SVG 栅格化与中文字体 | Cairo (`libcairo2`)、Noto Sans CJK | 系统包 / 字体包 |
| 扫描件 OCR / 特殊图片（可选） | `tesseract`（`chi_sim` / `eng`）、ImageMagick | 安装脚本 `--ocr` / `--extra-images` |
| 本地离线中文 TTS | `hexgrad/Kokoro-82M-v1.1-zh`（`server/models/kokoro/`） | `HF_HUB_OFFLINE=1`，固定 24 kHz WAV 输出 |
| 教学视频渲染 | HyperFrames CLI + Chromium（`video-finalize.mjs`） | `npm install -g hyperframes` + `npx hyperframes doctor` |
| 图表 MCP 与浏览器评审 | `@antv/mcp-server-chart@0.9.10`、Playwright Chromium | `npx` 预取缓存 + `playwright install chromium` |

> **关键运行约定**：
> - Agent Shell 通过 `LocalShellBackend(inherit_env=True)` 继承启动服务进程的系统环境；macOS 如缺失 `soffice`，需将 `/Applications/LibreOffice.app/Contents/MacOS` 加入 `PATH`。
> - Kokoro TTS 强制离线运行（`HF_HUB_OFFLINE=1`），不回退至在线 TTS。
> - 视频任务统一通过 `media-use/scripts/video-finalize.mjs` 完成音频装配、HyperFrames 渲染与 FFmpeg/ffprobe 验收，并将最终 MP4 写入会话 `output/` 目录。

---

## 核心 API 概览

所有 JSON 接口均采用统一响应信封 `{"code": 0, "message": "ok", "data": ...}`（失败时 `code` 为 HTTP 状态码 × 100），除注册/登录与健康探针外均需携带 `Authorization: Bearer <JWT>`。

| 模块 | 路由 | 说明 |
| :--- | :--- | :--- |
| **探针** | `GET /healthz`, `GET /readyz` | 存活与数据库就绪检查 |
| **认证与账号** | `POST /api/v1/auth/register`, `POST /api/v1/auth/login`, `GET /api/v1/profile` | 用户注册、登录与账号信息 |
| **学习者画像** | `GET /api/v1/learner-profile`, `PUT /api/v1/learner-profile` | 读写学习者画像并同步 `/memory/AGENTS.md` |
| **会话管理** | `POST/GET /api/v1/conversations`, `PATCH/DELETE /api/v1/conversations/{id}`, `GET /api/v1/conversations/{id}/messages` | 会话 CRUD 与有序多模态历史消息 |
| **运行与流式输出** | `POST /api/v1/conversations/{id}/runs`, `GET /api/v1/runs/{run_id}`, `POST /api/v1/runs/{run_id}/cancel`, `GET /api/v1/runs/{run_id}/events`, `GET /api/v1/runs/stream` | 发起提问/重生成、查询状态、取消任务与 SSE 断线续读 |
| **多模态附件** | `POST /api/v1/attachments`, `POST /api/v1/attachments/lookup`, `GET /api/v1/attachments/{id}/download` | 附件去重上传、哈希查询与原件下载 |
| **工作区产物** | `GET /api/v1/conversations/{id}/outputs`, `GET /api/v1/conversations/{id}/outputs/{file_path}` | 列出并读取会话 `output/` 下的最终成品 |

---

## 测试与评测复现

### 日常开发校验

```bash
# 前端类型检查、单元测试与生产构建（仓库根目录）
npm run typecheck
npm test
npm run build

# 后端全量测试（server/ 目录）
cd server
uv run --no-sync pytest -q
```

### 三阶段自动化验证与量化评测复现

```bash
cd server

# 阶段一：确定性护栏与进程组沙箱回归测试（零 LLM Token 消耗）
uv run --no-sync pytest tests/test_agent_guardrails.py -v

# 阶段二：上下文治理与零 Base64 快照基准（消耗少量真实 LLM Token 触发摘要）
uv run --no-sync python scripts/bench_context.py

# 阶段三：20 用例高压缩端到端任务评测（结果写入 scripts/eval_report.json）
uv run --no-sync python scripts/eval_agent.py --concurrency 4
```

### 计算机专业本地知识库同步（可选）

```bash
cd server
uv run --no-sync python knowledge_base/sync.py --dry-run   # 预览同步计划
uv run --no-sync python knowledge_base/sync.py             # 全量同步并清洗 6 大知识域语料
```

---

## 常见问题

| 现象 | 排查与处理 |
| :--- | :--- |
| 前端请求 `/api/*` 返回 500 | 确认后端已在 `127.0.0.1:9999` 启动，并与 `vite.config.ts` 代理目标（或 `VITE_API_TARGET`）一致 |
| Kokoro 报“模型文件缺失” | 重新执行 `bash script/install_system_deps.sh` 或按 [`server/README.md`](server/README.md#4-kokoro-tts-配置) 下载权重至 `server/models/kokoro/` |
| 英文/中英混合 TTS 报 `en_core_web_sm` 缺失 | 在 `server/` 执行 `uv sync --locked --inexact` |
| 视频渲染失败 | 运行 `npx --yes hyperframes doctor` 确认 Node ≥ 22、FFmpeg 与 Chromium 正常 |
| macOS 提示 `soffice` 不存在 | 安装 LibreOffice 并将 `/Applications/LibreOffice.app/Contents/MacOS` 加入 `PATH` |
| 字体渲染乱码 | 安装 Noto Sans CJK 字体包并重启后端服务 |

---

## 相关文档

- 后端架构边界、上下文预算算法、多模态链路与详细外部依赖配置：[`server/README.md`](server/README.md)
- 计算机专业本地知识库数据源清单与清洗规范：[`server/knowledge_base/README.md`](server/knowledge_base/README.md)
- 开发约定与代码规范：[`AGENTS.md`](AGENTS.md)
