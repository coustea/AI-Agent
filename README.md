# Mentorly · AI 学习辅导平台

Mentorly 是一个 AI 学习辅导平台：前端为 **React 19 + TypeScript + Vite** 单页应用，后端为 **FastAPI + SQLModel (SQLAlchemy Async) + MySQL** 异步服务，围绕 AI 对话辅导（DeepAgents 多智能体）、附件解析（图片视觉理解与 PDF/Word/PPT 文档）、学习者画像与可产出文件的工作区构建完整学习闭环。

---

## 目录

- [技术栈](#技术栈)
- [环境要求](#环境要求)
- [安装依赖](#安装依赖)
- [配置环境](#配置环境)
- [启动服务](#启动服务)
- [运行测试](#运行测试)
- [目录结构](#目录结构)
- [API 概览](#api-概览)
- [数据模型](#数据模型)
- [常见问题](#常见问题)

---

## 技术栈

| 分类 | 选型 |
|------|------|
| **前端** | React 19 · TypeScript · Vite · Tailwind CSS · Radix UI / Sonner · CodeMirror / KaTeX / 文件预览组件 |
| **后端核心** | Python ≥ 3.13 · FastAPI · SQLModel · SQLAlchemy 2.0 Async · `aiomysql` · Pydantic v2 · Loguru · Uvicorn |
| **鉴权** | PyJWT（HS256）· Passlib / bcrypt · 全局 `JWTAuthMiddleware` |
| **Agent 运行时** | DeepAgents · LangGraph · LangChain（OpenAI 兼容模型 · MCP · Tavily 联网搜索） |
| **文档解析与视觉** | PyMuPDF · python-docx · python-pptx · Pillow · 视觉模型（`models.vision`，图片理解） |
| **数据库** | MySQL 8.0+（`server/docker-compose.yml` 提供 MySQL 8.4 容器） |
| **技能运行时（可选）** | PptxGenJS · LibreOffice (`soffice`) · Poppler (`pdftoppm`) · Playwright · HyperFrames CLI · Kokoro (本地 TTS) · FFmpeg / `ffprobe` |
| **工程化** | `uv`（后端依赖）· `npm` / `pnpm`（前端依赖）· `pytest` · Vitest |

> 后端 Python 库全部声明在 `server/pyproject.toml`，由 `uv.lock` 锁定，无需手工逐个安装。

---

## 环境要求

| 依赖 | 版本要求 | 用途 | 是否必须 |
|------|----------|------|:--------:|
| Python | ≥ 3.13 | 后端运行时 | **必须** |
| uv | 最新版 | 后端依赖管理与虚拟环境（`uv sync` / `uv run`） | **必须** |
| MySQL | ≥ 8.0 | 业务数据库（`server/docker-compose.yml` 默认提供 8.4） | **必须** |
| Node.js | ≥ 22 | 前端构建与运行；MCP 服务（`npx @antv/mcp-server-chart`）依赖 Node | **必须** |
| FFmpeg / `ffprobe` | ≥ 4.0 | 视频生成与音视频流校验 | 可选（视频技能） |
| LibreOffice (`soffice`) + Poppler (`pdftoppm`) | 最新版 | PPTX 转 PDF 与逐页预览审查 | 可选（PPT 技能） |
| 中文字体（如 Noto Sans CJK） | 任意 | 课件与动画视频中文渲染 | 可选（PPT/视频技能） |
| espeak-ng + libsndfile | 最新版 | Kokoro 中文/英文 G2P 与音频后端 | 可选（语音技能） |
| Playwright（Chromium） | 随 `uv sync` 安装 | PPT 技能的页面视觉审查 | 可选（PPT 技能） |
| Kokoro-82M 模型 | 见下文下载命令 | 本地中文配音 | 可选（语音/视频技能） |

macOS / Ubuntu 安装系统工具示例：

```bash
# macOS
brew install uv ffmpeg poppler libreoffice espeak-ng libsndfile

# Ubuntu / Debian
sudo apt update
sudo apt install -y uv ffmpeg poppler-utils libreoffice espeak-ng libsndfile1
```

---

## 安装依赖

### 1. 后端 Python 库

```bash
cd server
uv sync
```

一次性安装 `pyproject.toml` 声明的全部运行库（FastAPI、SQLModel、aiomysql、PyJWT、LangChain/DeepAgents/LangGraph、PyMuPDF、python-docx/python-pptx、Pillow、Tavily、Loguru 等）与开发组测试库（`pytest`、`pytest-asyncio`、`aiosqlite`）。

### 2. 前端 Node 依赖

在仓库根目录执行（仓库已提供 `pnpm-lock.yaml`，`npm` 亦可）：

```bash
npm install
# 或
pnpm install
```

### 3. 启动 MySQL

```bash
cd server
docker compose up -d mysql
```

或使用本地 MySQL 手动建库：

```sql
CREATE DATABASE agent CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_as_cs;
```

服务启动时 `init_db()` 通过 `SQLModel.metadata.create_all` **自动创建缺失的表**，无需手工执行迁移。注意：`create_all` 不会修改已有表结构，开发期变更列定义后需重建数据库再重启。

### 4.（可选）下载 Kokoro 语音模型

仅在需要本地语音/配音时执行，约 344 MiB：

```bash
cd server
mkdir -p models/kokoro
HF_ENDPOINT=https://hf-mirror.com \
  uv run hf download hexgrad/Kokoro-82M-v1.1-zh \
  --revision 01e7505bd6a7a2ac4975463114c3a7650a9f7218 \
  --include "config.json" "kokoro-v1_1-zh.pth" "voices/*.pt" \
  --local-dir models/kokoro
```

---

## 配置环境

后端唯一权威配置源为 **`server/config.yaml`**（不使用 `.env`）。复制模板后填写：

```bash
cd server
cp config.example.yaml config.yaml
```

`config.yaml` 已被 `.gitignore` 忽略，请勿提交真实密钥。核心配置项：

| 配置键 | 必填 | 说明 |
|--------|:----:|------|
| `app.host` / `app.port` | 否 | 服务监听地址，默认 `127.0.0.1:9999` |
| `database.url` | **是** | MySQL 异步连接串，必须以 `mysql+aiomysql://` 开头，如 `mysql+aiomysql://user:password@127.0.0.1:3306/agent` |
| `database.pool_size` / `max_overflow` / `pool_recycle` | 否 | 连接池参数，默认 `20` / `30` / `1800` |
| `jwt.secret_key` | **是** | JWT 签名密钥，建议 ≥ 32 位随机字符 |
| `jwt.algorithm` / `jwt.expire_days` | 否 | 默认 `HS256` / 7 天 |
| `models.text` | **是** | 开发者配置的全局文本模型：`base_url`、`api_key`、`model_name`，以及 `context_window`、`max_output_tokens`、`timeout`、`connect_timeout`、`read_timeout`、`max_retries`、`max_concurrency`、`stream_chunk_timeout` 等运行参数。三项凭据缺一不可，`context_window` 必须显式配置正整数；`provider` 仅作展示，不决定请求协议 |
| `models.text.protocol` | 否 | 思考开启/关闭参数、思考字段与回传范围、输出 Token 字段及流式 usage；只从后端配置读取，不提供用户模型管理或会话模型切换接口 |
| `models.vision` | 否 | 视觉模型：用于图片理解与 PPT 逐页审查，如智谱 `glm-4.6v-flash`（OpenAI 兼容接口）。留空则视觉能力自动禁用 |
| `search.provider` / `api_key` / `max_results` | 否 | 联网搜索（Tavily）。`api_key` 留空自动禁用 |
| `paths.workspace` / `skills` / `logs` | 否 | 会话工作区、技能目录与日志目录，默认 `./workspace`、`./.agents/skills`、`./logs` |
| `chat.max_steps` / `shell_timeout` / `run_timeout` / `heartbeat_seconds` | 否 | Agent 步数上限、单次 Shell 超时（默认 7200s）、单轮运行超时（默认 14400s）、SSE 心跳间隔 |
| `chat.shell_env_passthrough` | 否 | 额外传递给 Agent Shell 的宿主环境变量名称列表，默认 `[]` |
| `attachments.max_bytes` / `max_extract_chars` / `max_per_message` | 否 | 单附件大小（默认 10 MiB）、文档解析字符上限（默认 24000）、单轮附件数（默认 5） |

### MCP 工具配置

`server/config/mcp.json` 声明 MCP Server，应用启动时由 LangChain `MCPAdapter` 自动连接并注入 Agent 工具。默认固定 `@antv/mcp-server-chart@0.9.10`（通过 `npx` 启动，依赖 Node）。凭据通过启动环境注入，`${VAR}` 缺失会直接报错。

---

## 启动服务

### 1. 后端（端口 9999）

```bash
cd server
source .venv/bin/activate
python -m app.main
```

- 单进程启动，**不启用文件监听与自动重载**；修改代码后手动停止重启。
- 健康检查：`GET /healthz`（存活）、`GET /readyz`（数据库就绪）。
- Swagger UI：<http://127.0.0.1:9999/docs>

### 2. 前端（端口 5173）

在仓库根目录执行：

```bash
npm run dev
```

浏览器访问 <http://localhost:5173>。Vite 将 `/api`、`/healthz`、`/readyz` 代理到后端，目标默认 `http://127.0.0.1:9999`，可用环境变量覆盖：

```bash
VITE_API_TARGET=http://127.0.0.1:9999 npm run dev
```

> 代理目标与后端实际端口不一致时前端会大量报 500，请先确认后端已启动。

---

## 运行测试

```bash
# 后端（测试用内存 SQLite，无需 MySQL）
cd server
uv run pytest            # 全量
uv run pytest -x         # 首个失败即停
uv run pytest tests/chat -q  # 指定模块

# 前端（Vitest）
npm run test

# 前端类型检查与生产构建（唯一前端校验入口）
npm run build
```

---

## 目录结构

```text
.
├── src/                              # React 19 + TypeScript 前端
│   ├── components/                   # UI 组件（auth / chat / workspace / files / profile / layout / ui）
│   ├── hooks/                        # useAuth、useChat、useTheme
│   ├── lib/                          # API 封装、SSE 客户端、消息块渲染、文件工具
│   ├── types/                        # 接口类型定义
│   ├── App.tsx / main.tsx            # 应用入口与工作区主界面
│   └── index.css
├── server/                           # FastAPI 后端工程
│   ├── app/
│   │   ├── auth/                     # 注册、登录、JWT 鉴权、个人资料
│   │   ├── chat/                     # 对话主链路
│   │   │   ├── agent/                # tutor / explorer / worker 多智能体装配
│   │   │   ├── attachments/          # 附件落盘、文档解析、图片视觉理解
│   │   │   ├── middleware/           # 文件、摘要、Token、工具守卫、追踪中间件
│   │   │   ├── tools/                # MCP 等工具加载
│   │   │   ├── api.py / service.py   # 路由与业务编排
│   │   │   ├── model.py              # OpenAI 兼容模型客户端
│   │   │   ├── workspace.py          # 会话工作区与路径防护
│   │   │   └── prompt.py             # 提示词模板与消息构建
│   │   ├── profile/                  # 学习者画像
│   │   ├── middleware/               # 全局 JWT 认证中间件
│   │   ├── config.py                 # config.yaml 解析与路径常量
│   │   ├── db.py / models.py         # 数据库引擎与会话 / SQLModel 表定义
│   │   ├── logger.py                 # Loguru 日志
│   │   ├── response.py               # HttpResponse 统一响应信封
│   │   └── main.py                   # 应用装配、生命周期与启动入口
│   ├── .agents/skills/               # Agent 技能包（pptx / docx / pdf / xlsx / hyperframes / kokoro-tts 等）
│   ├── config/                      # MCP 等子配置（mcp.json）
│   ├── tests/                       # pytest 测试（镜像 app/ 结构，使用内存 SQLite）
│   ├── models/kokoro/               # 本地 TTS 模型（gitignored，按需下载）
│   ├── workspace/ / logs/           # 会话工作区与日志（运行时生成）
│   ├── config.example.yaml           # 配置模板（复制为 config.yaml）
│   ├── docker-compose.yml            # 本地开发 MySQL 8.4
│   ├── pyproject.toml / uv.lock      # 后端依赖与锁定
│   └── README.md                     # 后端运行与技能工具链详细说明
├── public/                           # 静态公共资源
├── package.json / pnpm-lock.yaml     # 前端依赖
└── vite.config.ts                    # Vite 构建与开发代理配置
```

---

## API 概览

所有业务接口统一返回 `HttpResponse` 信封：`{ "code": 200, "message": "...", "data": ... }`。除注册/登录外均需 `Authorization: Bearer <JWT>`。

| 前缀 | 模块 | 核心端点 |
|------|------|----------|
| `/api/v1/auth` | auth | `POST /register`、`POST /login`、`GET /profile` |
| `/api/v1` | profile | `GET /learner-profile`、`PUT /learner-profile` |
| `/api/v1/conversations` | chat | `POST ""`、`GET ""`、`PATCH /{id}`、`DELETE /{id}`、`GET /{id}/messages` |
| `/api/v1/conversations/{id}/runs` | chat | `POST ""`（启动提问，返回 202）、`GET /latest`、`GET /runs/{run_id}`、`POST /runs/{run_id}/cancel`、`GET /runs/{run_id}/events`（SSE，支持断线补发） |
| `/api/v1/attachments` | chat | `POST /lookup`、`POST ""`（上传）、`GET /{id}/download` |
| `/api/v1/executions` | chat | `GET /{id}/logs?offset=`（读取命令执行日志） |
| `/api/v1/conversations/{id}/outputs` | chat | `GET ""`、`GET /{file_path}`（工作区产物列表与下载，支持视频 Range） |
| `/healthz` `/readyz` | 系统 | 存活与数据库就绪探测 |

聊天运行通过独立后台任务执行，SSE 断开不取消任务；停止操作调用显式取消接口。完整运行机制见 [server/README.md](server/README.md)。

---

## 数据模型

数据库表集中定义于 `server/app/models.py`，启动时自动建表：

| 业务域 | 数据表 |
|--------|--------|
| **用户与画像** | `users`、`learner_profiles` |
| **对话与消息** | `conversations`、`messages` |
| **运行与执行** | `agent_runs`、`run_events`、`command_executions` |
| **附件** | `attachments` |

时间列统一按 UTC 存取（MySQL `DATETIME(6)`）；UUID 主键为 `String(36)`；JSON 列不做索引。

---

## 常见问题

| 现象 | 排查与解决方向 |
|------|----------------|
| 启动报错 `models.text 必须完整配置` | `config.yaml` 中 `models.text` 的 `api_key`、`base_url`、`model_name` 必须齐全，且 `context_window` 为正整数 |
| 启动报错 `database.url` 为空 | 检查 `server/config.yaml` 存在且配置了 `mysql+aiomysql://` 连接串 |
| 数据库报列不存在 / 表结构不匹配 | `create_all` 不迁移旧表；开发环境删除并重建 `agent` 数据库后重启 |
| 前端大量 500 | Vite 代理目标与后端端口不一致，确认后端已在 9999 启动，必要时设置 `VITE_API_TARGET` |
| 图片识别不生效 | 检查 `models.vision` 三项配置；未配置时 `VisionClient.enabled=False`，视觉能力静默降级 |
| PPT 生成失败或中文乱码 | 确认 `soffice`、`pdftoppm` 与中文字体已安装并在 `PATH` 中 |
| 视频生成失败 | 确认根目录已安装依赖（`hyperframes` 可用）、Node ≥ 22、`ffmpeg` / `ffprobe` 可用 |
| `pytest` 报 `httpx.InvalidURL: Invalid port ':1]'` | 本机 `NO_PROXY` / `no_proxy` 含 `[::1]` 格式时触发，`unset NO_PROXY no_proxy` 后重跑 |
