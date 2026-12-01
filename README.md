# Mentorly · AI 学习辅导平台

Mentorly 是一个通用 AI 学习辅导系统：前端为 React 19 + TypeScript + Vite 单页应用，后端为 FastAPI + SQLModel + MySQL 异步服务。核心是 DeepAgents / LangGraph 驱动的 Tutor、Worker、Explorer 多智能体，支持 Skills、MCP、联网检索、文件与命令操作、视觉审核，并可把 PPT、文档、视频、图表等产物直接写入会话工作区。

---

## 目录

- [技术栈](#技术栈)
- [环境与依赖清单](#环境与依赖清单)
- [安装与配置](#安装与配置)
- [启动服务](#启动服务)
- [Agent 架构](#agent-架构)
- [目录结构](#目录结构)
- [API 概览](#api-概览)
- [运行测试](#运行测试)
- [常见问题](#常见问题)

---

## 技术栈

| 分类 | 选型 |
|------|------|
| 前端 | React 19 · TypeScript · Vite · Tailwind CSS · Radix UI · CodeMirror · KaTeX · 文件预览组件 |
| 后端 | Python ≥ 3.13 · FastAPI · SQLModel · SQLAlchemy 2.0 Async · aiomysql · Pydantic v2 · Loguru |
| 鉴权 | PyJWT（HS256）· Passlib/bcrypt · 全局 `JWTAuthMiddleware` |
| Agent | DeepAgents 0.7 · LangGraph 1.2 · LangChain 1.8（OpenAI 兼容端点 · MCP · Tavily） |
| 文件与视觉 | PyMuPDF · python-docx · python-pptx · Pillow · OpenAI 兼容视觉模型 |
| 数据库 | MySQL 8.0+（`server/docker-compose.yml` 提供 8.4 容器） |
| 技能工具链（可选） | LibreOffice · Poppler · Playwright · HyperFrames CLI · Kokoro 本地 TTS · FFmpeg |
| 工程化 | `uv`（后端）· `pnpm`/`npm`（前端）· pytest · Vitest |

后端依赖与版本锁定在 `server/pyproject.toml` 和 `server/uv.lock`。

---

## 环境与依赖清单

按能力分层：基础能力必须安装；文档 / PPT / 视频 / TTS 工具按需安装，缺失时对应技能报明确错误，不影响对话、文件与代码任务。

### 1. 必备运行环境

| 依赖 | 版本 | 用途 |
|------|------|------|
| Python | ≥ 3.13 | 后端运行时（`server/pyproject.toml` 声明 `requires-python >=3.13`） |
| uv | 最新版 | 后端依赖与虚拟环境（`uv sync` / `uv run`） |
| MySQL | ≥ 8.0 | 业务数据库；`server/docker-compose.yml` 提供 8.4 容器 |
| Node.js 与 npm/npx | ≥ 22 | 前端构建；MCP Server 与 HyperFrames CLI 通过 `npx` 启动 |
| Bash | 系统自带 | Agent 的 `execute` 工具以服务账户权限执行非交互命令 |

### 2. 后端 Python 库（由 `uv sync` 安装）

| 类别 | 主要库 |
|------|--------|
| Web / ORM | `fastapi[standard]`、`uvicorn`、`sqlmodel`、`SQLAlchemy 2.0`（经 SQLModel）、`aiomysql`、测试用 `aiosqlite` |
| 鉴权与配置 | `pyjwt`、`passlib[bcrypt]`、`pyyaml`、`pydantic v2`（经 FastAPI/SQLModel） |
| Agent 运行时 | `deepagents==0.7.38`、`langgraph==1.2.22`、`langchain-core==1.8.0`、`langchain-openai==1.8.0`、`langchain[mcp]`、`langchain-tavily` |
| 日志与网络 | `loguru`、`httpx`、`requests`、`mutagen` |
| 文档解析 | `PyMuPDF`、`python-docx`、`python-pptx`、`markitdown[pptx]`、`pypdf`、`openpyxl`、`pandas`、`xlrd`、`beautifulsoup4`、`lxml`、`markdown`、`defusedxml` |
| 图片与多媒体 | `Pillow`、`fonttools`、`pygments`、`mutagen`、`soundfile` |
| TTS 推理 | `torch`、`kokoro`、`misaki[zh]`、`en_core_web_sm`、`numpy`、`huggingface-hub` |
| 视觉与浏览器 | `playwright`（Python 包，Chromium 二进制需单独安装）、`google-genai`、`anthropic` |
| 测试 | `pytest`、`pytest-asyncio`、`python-jose`、`vulture` |

版本与传递依赖锁定在 `server/uv.lock`，不要用系统 pip 逐项安装替代。

### 3. 前端 Node 依赖（由 `pnpm install` 安装）

| 类别 | 主要包 |
|------|--------|
| 框架与 UI | `react`、`react-dom`、`@radix-ui/*`、`sonner`、`lucide-react`、`tailwindcss`、`@tailwindcss/vite` |
| 构建与测试 | `vite`、`typescript`、`vitest`、`@vitejs/plugin-react`、`vite-plugin-static-copy` |
| Markdown 与代码展示 | `streamdown`、`@streamdown/cjk`、`@streamdown/code`、`@streamdown/math`、`@uiw/react-codemirror`、`@codemirror/language-data`、`katex` |
| 文件预览 | `@embedpdf/viewer-react`、`@file-viewer/react`、`@file-viewer/vite-plugin` 及 `renderer-word/presentation/spreadsheet`、`@libmedia/avplayer-ui`、`yet-another-react-lightbox`、`rtf.js` |
| 工具类 | `clsx`、`tailwind-merge`、`@iconify/react`、`@iconify-icons/vscode-icons` |

`@file-viewer/vite-plugin` 在 dev/build 时从锁定依赖生成 `public/flyfish-viewer-assets.json` 与 `public/vendor/` 下的渲染资源（已 gitignore），renderer 包必须保留。

### 4. 系统工具（按能力可选）

| 能力 | 需要的系统工具 | 安装示例 |
|------|----------------|----------|
| TTS 语音合成 | `espeak-ng`、`libsndfile` | macOS `brew install espeak-ng libsndfile`；Ubuntu `apt install espeak-ng libsndfile1` |
| TTS / 视频转码 | `ffmpeg`、`ffprobe`（≥ 4.0） | macOS `brew install ffmpeg`；Ubuntu `apt install ffmpeg` |
| PPT / Office 转 PDF、Excel 公式重算 | LibreOffice (`soffice`) | macOS `brew install libreoffice`；Ubuntu `apt install libreoffice` |
| PDF 转图片逐页审核 | Poppler (`pdftoppm`) | macOS `brew install poppler`；Ubuntu `apt install poppler-utils` |
| 文档格式转换 | `pandoc`（处理 `.doc`/`.odt`/`.rtf`/`.tex` 等小众格式） | macOS `brew install pandoc`；Ubuntu `apt install pandoc` |
| PPT 页面视觉审核 | Playwright 的 Chromium 二进制 | `cd server && uv run python -m playwright install chromium` |
| 中文渲染 | 中文字体（如 Noto Sans CJK） | 系统字体包或手动安装 |
| 图表 MCP | Node/npx（启动 `@antv/mcp-server-chart@0.9.10`） | 随 Node.js 安装 |

### 5. TTS 所需环境与模型

语音合成由 `server/.agents/skills/kokoro-tts/scripts/kokoro_tts.py` 使用本地模型完成，不使用在线 TTS：

- Python 库（已由 `uv sync` 安装）：`kokoro`、`torch`、`misaki[zh]`、`en_core_web_sm`（英文 G2P）、`soundfile`、`numpy`、`huggingface-hub`。
- 系统库：`espeak-ng`（OOV 后备）、`libsndfile`（WAV 读写）。
- 模型权重放 `server/models/kokoro/`（约 344 MiB，不入库）：`config.json`、`kokoro-v1_1-zh.pth`、`voices/*.pt`；下载命令见 [server/README.md](server/README.md#环境安装与验证)。
- 输出为 24 kHz / 16-bit / 单声道 WAV；需要 MP3 时用 FFmpeg 转码。

### 6. 视频渲染所需环境

- HyperFrames CLI：`npx hyperframes <command>`，需要 Node.js ≥ 22；版本与参数以 `npx hyperframes --help` 为准。
- FFmpeg / `ffprobe`：视频编码与音视频校验；硬件编码（`nvenc` / `videotoolbox` / `vaapi` / `qsv`）取决于本机 FFmpeg 构建，不是必需。
- 浏览器：HyperFrames 逐帧渲染依赖 Chromium / Playwright 浏览器环境。
- 配音：使用上节 Kokoro TTS，不是 `npx hyperframes tts` 或其他 TTS 方案。
- 素材处理：`media-use` 技能可调用 HeyGen（需环境变量与账号）或本地 FFmpeg、图片处理工具；具体见技能文档。

### 7. PPT 生成所需环境

- `ppt-master` 技能以 Python 标准库 + SVG/模板为主；其 `requirements.txt` 列出按需安装的可选库：`PyYAML`、`python-pptx`、`XlsxWriter`、`skia-pathops`、`uharfbuzz`、`PyMuPDF`、`mammoth`、`markdownify`、`ebooklib`、`nbconvert`、`openpyxl`、`Pillow`、`numpy`、`requests`、`beautifulsoup4`、`curl_cffi`、`google-genai`、`flask`、`edge-tts` 等。后端 `pyproject.toml` 已包含其中一部分，其余按需安装。
- 页面视觉审核：`playwright` Python 包 + Chromium 二进制（见上表）。
- PPTX 转 PDF / 图片：LibreOffice (`soffice`) 与 Poppler (`pdftoppm`)。
- 上游 `pptx`、`docx`、`xlsx` 技能按各自 SKILL.md 使用 `pptxgenjs`、`docx` 等 npm 包（技能文档标注为预装，缺失时才安装），并依赖 LibreOffice 做转换与公式重算。
- 中文字体与 SVG 图标素材需预先具备；技能自带模板与图标库。

### 8. 配置与环境注入

Agent 的 Shell 由后端注入运行环境，保留真实 `PATH`、`HOME`、区域设置与 `NODE_PATH`，并提供：

| 变量 | 含义 |
|------|------|
| `$WORKSPACE` | 当前会话工作区 |
| `$SKILLS_DIR` | 技能目录（`server/.agents/skills`） |
| `$SERVER_DIR` | 后端项目目录 |
| `$SERVER_PYTHON` | 后端虚拟环境的 Python 解释器绝对路径 |

额外的宿主环境变量需在 `agent.execution.shell_env_passthrough` 按名称列出；不要放入服务凭据。Shell 使用服务账户权限，不提供操作系统级沙箱。

---

## 安装与配置

```bash
# 后端依赖
cd server && uv sync

# 前端依赖（仓库根目录）
cd .. && pnpm install     # 或 npm install

# 数据库
cd server && docker compose up -d mysql
```

服务启动时 `init_db()` 用 `SQLModel.metadata.create_all` 创建缺失的表；它不会修改已有表结构，开发期改字段后需重建数据库。

后端唯一配置源是 `server/config.yaml`（已被 `.gitignore` 忽略），从模板复制：

```bash
cd server && cp config.example.yaml config.yaml
```

主要配置项：

| 配置键 | 说明 |
|--------|------|
| `app.host` / `app.port` | 监听地址，默认 `127.0.0.1:9999` |
| `database.url` | `mysql+aiomysql://user:password@127.0.0.1:3306/agent` |
| `jwt.secret_key` | JWT 签名密钥，建议 ≥ 32 位随机字符 |
| `agent.llm` | 文本模型：`base_url`、`api_key`、`model`、`context_window`、输出上限（按端点选 `max_tokens`）、超时、重试；`extra_body` / `thinking_extra_body` 控制供应商特有参数 |
| `agent.vision` | 视觉模型；留空则视觉审核工具不注册，接口留空凭据时自动禁用 |
| `agent.execution` | `max_steps`、`max_concurrency`（子任务并行上限）、`run_timeout`、`shell_timeout`、`shell_env_passthrough` |
| `agent.context` | Tutor/Worker 共用工作预算、Explorer 独立预算、工具历史裁剪与摘要触发阈值 |
| `search` | Tavily 联网搜索；`api_key` 留空自动禁用 |
| `paths` | 工作区、技能目录、日志目录 |
| `chat.heartbeat_seconds` | SSE 心跳间隔 |
| `attachments` | 单附件大小、文档解析字符上限、单轮附件数 |

`server/config/mcp.json` 声明 MCP Server。应用启动时由 `MCPAdapter` 建立连接并发现工具，工具在应用生命周期内复用；`${VAR}` 引用启动环境变量，缺失即报错。系统代码不预设任何固定 MCP 工具名。

---

## 启动服务

```bash
# 后端：端口 9999
cd server
source .venv/bin/activate
python -m app.main

# 前端：端口 5173（仓库根目录）
pnpm dev
```

Vite 把 `/api`、`/healthz`、`/readyz` 代理到 `http://127.0.0.1:9999`，可用 `VITE_API_TARGET` 覆盖。健康检查：`/healthz`、`/readyz`；Swagger UI：<http://127.0.0.1:9999/docs>。

服务不监听源码变化，改代码后需手动重启。

---

## Agent 架构

| 角色 | 职责 | 主要工具 |
|------|------|----------|
| Tutor | 理解需求、判断复杂度、制定计划、委派独立任务、集成与最终验收；简单任务直接完成 | 文件/命令工具、Skills、MCP、联网检索、视觉审核、`task` 委派 |
| Worker | 完成边界明确的局部模块：写代码、生成文件、局部构建与验证 | 文件/命令工具、Skills、MCP、视觉审核 |
| Explorer | 只读检索：本地源码、文档、联网查证与信息归纳 | `ls` / `read_file` / `glob` / `grep`、联网检索 |

- 三个 Agent 在独立文件装配（`server/app/chat/agent/`），Prompt 全部为 Markdown（`server/app/chat/prompts/`）。
- 无依赖的子任务由 Tutor 在同一次响应中批量提交多个 `task` 调用，由 LangGraph 原生工具节点并行执行；`agent.execution.max_concurrency` 控制上限，不自建调度器。
- 工具历史裁剪、摘要压缩与 Token 观测全部由中间件负责；`ToolHistoryEdit` 在清理大段工具结果时保留参数摘要，避免历史中出现空参数调用。
- 模型流式工具分片按调用 id 归属，无法判断归属时报协议错误，不静默合并；错误参数不会执行工具，参数错误返回明确回执供模型有限修复。
- 视觉审核有独立并发上限与有限重试；局部子任务或外部服务失败不会无条件取消其他独立任务，已生成产物保留并如实说明审核状态。
- 每轮运行保存原生消息与有效上下文快照；继续任务时先检查工作区已有产物，只补做未完成部分。

产物统一写入会话工作区的 `output/` 目录，前端直接从产物列表接口读取，不做额外产物注册。

---

## 目录结构

```text
.
├── src/                         # React 前端
│   ├── components/              # 组件（auth/chat/files/profile/workspace/ui）
│   ├── hooks/                   # useAuth、useChat、useTheme
│   ├── lib/                     # API、SSE、消息块、文件工具
│   └── types/                   # 接口类型
├── server/                      # FastAPI 后端
│   ├── app/
│   │   ├── chat/
│   │   │   ├── agent/           # tutor.py / worker.py / explorer.py
│   │   │   ├── middleware/      # 上下文、文件、摘要、Token、工具守卫与追踪
│   │   │   ├── tools/           # MCP、联网搜索、视觉审核
│   │   │   ├── prompts/         # agents/、middleware/、tasks/、workspace.md
│   │   │   ├── attachments/     # 附件落盘、解析与视觉理解
│   │   │   └── api.py / service.py / stream.py / model.py / workspace.py
│   │   ├── auth/ profile/       # 鉴权与学习者画像
│   │   ├── config.py / main.py / models.py / db.py / logger.py / response.py
│   ├── .agents/skills/          # Agent 技能包
│   ├── config/mcp.json          # MCP Server 配置
│   ├── tests/                   # pytest 测试（扁平组织）
│   ├── config.example.yaml      # 配置模板
│   └── pyproject.toml / uv.lock # 依赖与锁定
├── public/                      # 静态资源（预览库运行时生成部分已忽略）
└── package.json / pnpm-lock.yaml / vite.config.ts
```

---

## API 概览

业务接口统一返回 `{ "code": 200, "message": "...", "data": ... }`。除注册/登录外均需 `Authorization: Bearer <JWT>`。

| 前缀 | 核心端点 |
|------|----------|
| `/api/v1/auth` | `POST /register`、`POST /login`、`GET /profile` |
| `/api/v1` | `GET /learner-profile`、`PUT /learner-profile` |
| `/api/v1/conversations` | `POST ""`、`GET ""`、`PATCH /{id}`、`DELETE /{id}` |
| `/api/v1/conversations/{id}` | `GET /messages`、`POST /runs`（202 启动）、`GET /runs/latest` |
| `/api/v1/runs/{id}` | `GET ""`、`POST /cancel`、`GET /events`（SSE，支持断线补发） |
| `/api/v1/attachments` | `POST /lookup`、`POST ""`、`GET /{id}/download` |
| `/api/v1/executions/{id}/logs` | 按字节游标读取命令日志 |
| `/api/v1/conversations/{id}/outputs` | 产物列表与鉴权下载（支持视频 Range） |
| `/healthz` `/readyz` | 存活与数据库就绪探测 |

聊天在独立后台任务中执行：HTTP 断开不取消任务，停止需调用显式取消接口；SSE 事件持久化并可按 cursor 补发。

---

## 运行测试

```bash
# 后端（测试使用内存 SQLite，无需 MySQL）
cd server
uv run pytest -q

# 前端
cd ..
pnpm typecheck
pnpm test
pnpm build
```

后端测试覆盖子 Agent 并发与取消、模型流协议、上下文裁剪、文件写入、SSE 与产物访问；前端测试覆盖消息块、附件、SSE 与文件工具。

---

## 常见问题

| 现象 | 处理 |
|------|------|
| 启动报模型配置错误 | 检查 `agent.llm` 的 `base_url`、`api_key`、`model` 是否齐全，`context_window` 是否为正整数 |
| 数据库连接失败 | 确认 `database.url` 使用 `mysql+aiomysql://`，且 MySQL 已启动 |
| 表结构不匹配 | `create_all` 不迁移旧表，开发环境重建数据库后重启 |
| 前端大量 500 | 确认后端在 9999 端口运行；必要时设置 `VITE_API_TARGET` |
| 图片审核不生效 | `agent.vision` 未配置时工具不会注册；检查三项凭据 |
| 视觉审核 429 | 工具有限退避重试并转为可恢复错误；产物保留，可稍后重试 |
| 任务中断后重复执行 | 继续任务时先检查工作区已有产物，只补做缺失部分 |
| `pytest` 报 `httpx.InvalidURL` | 本机 `NO_PROXY` 含 `[::1]` 时会触发，`unset NO_PROXY no_proxy` 后重跑 |
