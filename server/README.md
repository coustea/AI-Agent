# Mentorly 后端服务 (`server/`)

基于 Python 3.13+、FastAPI、SQLModel 与 MySQL 的异步后端，提供认证、会话、SSE 流式对话、附件解析、学习者画像与工作区产物访问。对话由 DeepAgents / LangGraph 驱动的 Tutor、Worker、Explorer 多智能体执行，可按任务需要加载 Skills、MCP、联网检索、文件/命令与视觉审核能力。项目总览见 [根目录 README](../README.md)。

---

## 技术栈

| 类别 | 选型 |
|------|------|
| Web 与 ORM | FastAPI · SQLModel · SQLAlchemy 2.0 Async · Pydantic v2 |
| 数据库 | MySQL 8.0+ · aiomysql（测试使用 aiosqlite） |
| 鉴权 | PyJWT（HS256）· Passlib/bcrypt · `JWTAuthMiddleware` |
| Agent | DeepAgents 0.7 · LangGraph 1.2 · LangChain 1.8 · Tutor/Worker/Explorer |
| 模型 | OpenAI 兼容文本与视觉端点（配置见 `config.yaml`） |
| 工具 | MCP（`langchain.mcp`）· Tavily · 视觉审核 · 工作区文件与 Shell |
| 测试 | pytest · pytest-asyncio |

---

## 目录结构

```text
server/
├── app/
│   ├── chat/
│   │   ├── agent/            # tutor.py / worker.py / explorer.py 显式装配
│   │   ├── middleware/       # 上下文编辑、文件工具、摘要、Token、工具守卫、追踪
│   │   ├── tools/            # mcp.py / search.py / vision.py
│   │   ├── prompts/          # agents/、middleware/、tasks/、workspace.md
│   │   ├── attachments/      # 附件存储、解析流水线、图片理解
│   │   ├── api.py            # HTTP 与 SSE 路由
│   │   ├── service.py        # 运行生命周期、持久化与产物访问
│   │   ├── stream.py         # 图事件到前端事件的转换与统计
│   │   ├── model.py          # OpenAI 兼容客户端与流式协议适配
│   │   ├── context.py        # 本轮上下文准备
│   │   ├── prompt.py         # 提示词加载与消息构建
│   │   └── workspace.py      # 会话工作区、路径防护与 Shell 执行
│   ├── auth/ profile/        # 认证与学习者画像
│   ├── middleware/           # 全局 JWT 中间件
│   ├── config.py             # config.yaml 解析
│   ├── db.py / models.py     # 会话与 SQLModel 表定义
│   ├── logger.py / response.py / main.py
│   ├── config/mcp.json       # MCP Server 配置
│   ├── .agents/skills/       # Agent 技能包
│   ├── config.example.yaml   # 配置模板
│   ├── tests/                # pytest 测试
│   └── pyproject.toml / uv.lock / docker-compose.yml
```

Agent Prompt 全部为 Markdown，带 YAML Frontmatter 保存名称与描述；装配代码只负责模型、工具、Prompt、中间件与子智能体，不内嵌长提示词。

---

## 快速启动

```bash
cd server
uv sync                          # Python >= 3.13
cp config.example.yaml config.yaml
# 填写 database.url、jwt.secret_key、agent.llm
docker compose up -d mysql
source .venv/bin/activate
python -m app.main               # 单进程，不监听文件变化
```

`config.yaml` 已被忽略，不入库。主要配置：

| 键 | 说明 |
|----|------|
| `agent.llm` | 文本模型端点、密钥、模型名、上下文窗口、输出上限、超时、重试、`extra_body` / `thinking_extra_body` |
| `agent.vision` | 视觉模型；凭据留空则不注册审核工具；`max_concurrency` 独立限制视觉并发 |
| `agent.execution` | `max_steps`、`max_concurrency`、`run_timeout`、`shell_timeout`、`shell_env_passthrough` |
| `agent.context` | `working_tokens`（Tutor/Worker 共用）、Explorer 独立预算、工具历史裁剪与摘要阈值 |
| `search` | Tavily；`api_key` 留空自动禁用 |
| `paths` / `logging` / `chat` / `attachments` | 目录、日志、心跳与附件限制 |

Swagger UI：<http://127.0.0.1:9999/docs>；健康检查：`/healthz`、`/readyz`。

---

## Agent 执行机制

- **职责**：Tutor 理解需求、判断复杂度、制定计划、委派独立任务、集成与最终验收，简单任务直接完成；Worker 完成边界明确的局部模块并做局部验证；Explorer 只读检索本地文件与联网资料，返回摘要而非原文。
- **并发**：无依赖的子任务由 Tutor 在同一次模型响应中提交多个 `task` 调用，由 LangGraph 原生工具节点并发执行，上限由 `agent.execution.max_concurrency` 控制；不自建调度器，也不增加后台服务。
- **工具**：Tutor 与 Worker 绑定项目内置工具、Skills、动态 MCP 工具与视觉审核；Explorer 只绑定只读文件工具与联网搜索；框架工具由对应中间件提供，不重复注册。
- **上下文**：工具历史裁剪、摘要压缩与 Token 估算只由中间件处理。`ToolHistoryEdit` 清理历史工具结果时保留参数摘要，避免模型模仿空参数调用；Tutor 与 Worker 共用输入输出预算，Explorer 使用较小预算。
- **可靠性**：流式工具分片按调用 id 归属，无法归属时报协议错误；参数错误返回回执供模型有限修复；同一调用连续失败达到上限后停止重放；视觉限流有限重试后转为可恢复错误，已生成产物保留。
- **工作区**：每轮会话工作区为 `workspace/chat/{user_id}/{conversation_id}/`，最终产物放 `output/`；同一物理文件加锁，追加写入按字节位置校验；技能与附件只读。
- **恢复**：继续任务时先检查已有文件与产物，只补做缺失部分；Service 在工具阶段完成后按节流写入上下文快照，不因局部失败重放已完成步骤。

### 运行与 SSE

- `POST /api/v1/conversations/{id}/runs` 返回 202 与运行标识；`content` 为空表示重新生成最后一轮。
- `GET /api/v1/runs/{id}/events?after=cursor` 订阅持久事件，支持断线补发；HTTP 断开不取消后台任务。
- `POST /api/v1/runs/{id}/cancel` 显式取消，等待子进程与结果保存完成。
- `GET /api/v1/executions/{id}/logs?offset=` 按字节游标读取最多 64 KiB 日志。
- `GET /api/v1/conversations/{id}/outputs` 列出 `output/` 内成品；下载接口支持视频 Range。

服务重启会把遗留运行标记为 `interrupted`，不自动重放命令。Shell 使用服务账户权限，没有操作系统级沙箱；命令预检只拦截明显高危操作。

---

## MCP

应用启动时读取 `config/mcp.json`，由 `MCPAdapter` 建立连接并发现工具，工具在应用生命周期内复用；配置或连接失败会阻止启动：

```json
{"mcpServers":{"remote":{"url":"https://example.com/mcp","transport":"streamable-http","headers":{"Authorization":"Bearer ${MCP_TOKEN}"}}}}
```

`${VAR}` 从启动环境展开，缺失即报错，不把密钥写入配置。系统不预设固定工具名，新增 Server 只需修改配置并重启。

---

## 环境安装与验证

完整依赖清单见 [根目录 README](../README.md#环境与依赖清单)。以下为后端侧的安装与自检命令；Agent 复用服务 PATH 与真实 HOME 中已有的工具链，Python 优先使用 `server/.venv`，从会话目录运行时显式指定项目：

```bash
uv run --no-sync --project "$SERVER_DIR" python script.py
```

### 1. 必备环境

| 依赖 | 验证命令 |
|------|----------|
| Python ≥ 3.13 | `python -V` |
| uv | `uv --version` |
| Node.js ≥ 22 | `node -v && npx -v` |
| MySQL ≥ 8.0 | `mysql --version` |
| `uv sync` 完成 | `uv run python -c 'import fastapi, deepagents, langgraph; print("ok")'` |

### 2. TTS（Kokoro）

Python 库由 `uv sync` 安装（`kokoro`、`torch`、`misaki[zh]`、`en_core_web_sm`、`soundfile`、`numpy`、`huggingface-hub`），系统还需 `espeak-ng` 与 `libsndfile`：

```bash
# macOS
brew install espeak-ng libsndfile
# Ubuntu / Debian
sudo apt install -y espeak-ng libsndfile1
```

模型不入库，需手动下载到 `server/models/kokoro/`（约 344 MiB）：

```bash
cd server
mkdir -p models/kokoro
HF_ENDPOINT=https://hf-mirror.com \
  uv run hf download hexgrad/Kokoro-82M-v1.1-zh \
  --revision 01e7505bd6a7a2ac4975463114c3a7650a9f7218 \
  --include "config.json" "kokoro-v1_1-zh.pth" "voices/*.pt" \
  --local-dir models/kokoro
```

### 3. 视频渲染

HyperFrames 通过 `npx` 运行，需要 Node.js ≥ 22；FFmpeg / ffprobe 用于编码与音视频校验：

```bash
npx hyperframes --version
npx hyperframes render --help
ffmpeg -version && ffprobe -version
ffmpeg -encoders | grep -E 'nvenc|videotoolbox|vaapi|qsv'   # 仅用于确认硬件编码能力
```

浏览器渲染依赖 Playwright Chromium（Python 包已由 `uv sync` 安装，浏览器二进制需单独下载）：

```bash
cd server
uv run python -m playwright install chromium
```

配音使用上节 Kokoro 脚本，不是 `npx hyperframes tts` 或其他 TTS。

### 4. PPT / Office

LibreOffice (`soffice`) 用于 PPTX/DOCX 转 PDF 与 Excel 公式重算；Poppler (`pdftoppm`) 用于逐页图片审核；PPT 页面视觉审核使用 Playwright + Chromium：

```bash
# macOS
brew install libreoffice poppler
# Ubuntu / Debian
sudo apt install -y libreoffice poppler-utils
soffice --version && pdftoppm -v
```

中文渲染需安装中文字体（如 Noto Sans CJK）。`ppt-master` 技能自带模板与图标库；其 `requirements.txt` 中的其余 Python 库按需安装，后端 `pyproject.toml` 已覆盖大部分。`pptx` / `docx` / `xlsx` 技能使用的 `pptxgenjs`、`docx` 等 npm 包按技能文档处理。

### 5. 完整自检

```bash
cd server
uv run pytest -q                                  # 后端测试
uv run python -c 'import torch, kokoro, misaki, soundfile; print("tts ok")'
uv run python -c 'from playwright.sync_api import sync_playwright; print("browser api ok")'
node -v && npx hyperframes --version && ffmpeg -version | head -1
```

未安装的可选能力会在对应技能执行时报明确错误，不影响对话与代码任务。

---

## 测试

```bash
cd server
uv run pytest -q
uv run pytest tests/test_concurrency_and_protocol.py -q   # 仅并发与协议
uv run pytest tests/test_model_stream.py -q              # 仅模型流协议
```

测试使用内存 SQLite 与脚本化模型，不访问真实模型或生产数据库。真实语音/渲染能力需先安装对应工具与模型，未验证的能力不在文档中标记为已验证。
