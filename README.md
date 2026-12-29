# Mentorly

Mentorly 是一个 AI 学习工作台。你可以上传课程讲义，围绕原文提问，再把讲解整理成可下载的笔记、课件或练习。一次提问用到的附件留在当前会话，反复查阅的资料可以保存到个人知识库。

![Mentorly 新对话页面，左侧可打开个人知识库和学习画像，中间可添加附件，右上角可查看产物](assets/readme/workbench.png)

*当前前端的实机截图，使用演示用户和空会话数据。*

## 目录

[快速开始](#快速开始) · [第一次使用](#第一次使用) · [系统架构](#系统架构) · [对话执行流程](#对话执行流程) · [知识库检索](#知识库检索) · [配置参考](#配置参考) · [接口示例](#接口示例) · [开发与测试](#开发与测试) · [常见问题](#常见问题) · [项目与许可](#项目与许可)

## 快速开始

主 Agent 可以在后端所在的主机上执行 Shell 命令。

### 1. 准备环境

| 依赖 | 用途 |
| --- | --- |
| Git、Node.js 22.12+ 和 npm | 获取源码、运行前端 |
| Python 3.13 和 [uv](https://docs.astral.sh/uv/getting-started/installation/) | 安装锁定的后端依赖并运行 FastAPI |
| Docker Compose，或已有的 MySQL | 仓库提供 MySQL 8.4 的本地配置 |
| 任意 OpenAI 兼容模型接口 | 在独立文件 `server/models.json` 中登记厂商与模型（`base_url`、`api_key`、模型能力与思考档位参数），支持 OpenAI、DeepSeek、OpenRouter、Ollama、vLLM 等 |

```bash
git clone --branch mentorly https://github.com/coustea/AI-Agent.git
cd AI-Agent
npm ci
cd server
uv sync --locked --inexact
docker compose up -d mysql
docker compose ps
```

等 MySQL 就绪后继续。使用已有数据库时，跳过最后两条命令，提前建好目标数据库。Mentorly 维护自身独立的 MySQL 数据库；启动时只创建缺失的表，**不会修改已有表结构**；表结构变更不提供迁移脚本，开发环境请直接删除并重建整个数据库。

### 2. 配置后端

在 `server/` 下编辑 [config.yaml](server/config.yaml) 与 [models.json](server/models.json)。两个文件都受 Git 跟踪，请使用自己的服务地址和凭据，提交前检查差异。不要使用仓库里已有的密钥。

1. 对照 [docker-compose.yml](server/docker-compose.yml) 核对 `database.url` 的账号、数据库名和端口。MySQL 连接串格式为 `mysql+aiomysql://用户:密码@127.0.0.1:3306/库名`。Mentorly 后端运行事件使用进程内内存通道，不依赖 Redis。
2. 在 `server/models.json` 中登记厂商与模型：一个厂商下可配置多个模型；厂商填写 `base_url`、`api_key`（直接写配置中的字面量，不读取环境变量）与 `models` 数组；每个模型必须完整声明 `id`、`upstream_model`、`inputs`（`text` / `image`）、`context_window`、`max_output_tokens`、`output_limit_field`（`max_tokens` / `max_completion_tokens` / 空字符串）、`stream_usage`、`reasoning`（按 `off` / `low` / `high` / `max` 档位配置的请求参数映射）。所有字段必填，缺失或非法时启动失败；模型目录完全来自该文件，不调用 `/v1/models` 动态发现；顶部必须声明 `timeout_seconds`、`max_retries`。
3. `agent.model` 是系统主模型（填写 `models.json` 中的模型 `id`，用户未选择模型时使用）；`agent.vision.model` 是 `review` 图片分析工具使用的视觉模型（必须指向 `models.json` 中支持 `image` 输入的模型）；两者启动时校验，不存在或不支持图片输入会阻止启动。不用联网搜索时保留 `search` 段并将 `search.api_key` 留空。

```json
{
  "timeout_seconds": 300.0,
  "max_retries": 3,
  "providers": {
    "deepseek": {
      "base_url": "https://api.deepseek.com/v1",
      "api_key": "your_deepseek_api_key",
      "models": [
        {
          "id": "deepseek-chat",
          "upstream_model": "deepseek-chat",
          "inputs": ["text"],
          "context_window": 131072,
          "max_output_tokens": 8192,
          "output_limit_field": "max_tokens",
          "stream_usage": true,
          "reasoning": {
            "off": { "reasoning_effort": "none" },
            "high": { "reasoning_effort": "high" }
          }
        }
      ]
    }
  }
}
```

在启动后端的终端执行下面的命令：

```bash
uv run --no-sync python -m app.main
```

可选 MCP Server 在 `server/config/mcp.json` 中声明；该文件不存在时不会加载任何 MCP，可直接体验对话。

### 3. 检查服务并启动前端

在仓库根目录打开另一个终端。

```bash
curl -fsS http://127.0.0.1:9999/healthz
curl -fsS http://127.0.0.1:9999/readyz
npm run dev
```

两次请求的 `data.status` 应分别为 `ok` 和 `ready`。第二个探针检查 MySQL 的连接，模型调用需要在首次对话中验证。

打开 [学习工作台](http://localhost:5173)，注册账号并登录。后端的 [交互式接口文档](http://127.0.0.1:9999/docs) 和 [OpenAPI 描述](http://127.0.0.1:9999/openapi.json) 可用于单独调试接口。

本地开发也可以用统一脚本一次管理前后端服务（后端 `9999`、Vite `5173`）：

```bash
./script/dev-services.sh start     # 启动前后端并等待健康检查
./script/dev-services.sh stop      # 停止前后端
./script/dev-services.sh restart   # 重启全部
./script/dev-services.sh status    # 查看 PID、端口与 HTTP 状态
```

日志和 PID 保存在未跟踪的 `.dev-services/` 目录。也可在命令后加 `backend` 或 `frontend` 只操作单个服务。

## 第一次使用

先在「新建对话」里发一条无需附件的问题，确认回答能够逐步显示。刷新页面，检查历史消息是否还在。

> 用一个丢包的例子解释 TCP 为什么需要三次握手。先给我一张三行对照表，再出一道判断题，等我回答后再给解析。

接着可以用同一门课的讲义试一次完整流程。

1. 在对话中说明自己的学习目标和基础，例如「我会写 Python，第一次学习计算机网络」。成功对话结束后系统会后台自动生成并更新只读「学习画像」，打开即可查看知识点图谱与学习偏好。
2. 用「添加附件」上传本节课的 PDF，要求助手根据原文解释术语，并标明对应小节。前端每条消息最多添加 5 个附件，单个文件大小上限为 10 MiB。
3. 发送「把本轮的例子和错题整理成 `复习笔记.md`，保存到 `output/`」。生成后从右上角「产物」预览或下载文件。
4. 需要在新对话中继续查阅这份讲义时，打开「个人知识库」，新建课程集合并上传文档。等索引就绪后再提问，可明确要求只检索个人资料。

前端支持 Markdown、代码、PDF、Office 文档、图片和音视频预览。制作 PPT、转换 PDF、合成语音或渲染视频还需要对应的[外部工具](#可选的文件生成工具)。

## 系统架构

![系统架构。React 通过 HTTP 和 SSE 连接 FastAPI，业务服务协调 MySQL、本地存储和智能体引擎](assets/readme/architecture.png)

图中各层表示代码职责。FastAPI、业务服务和智能体引擎运行在同一个 Python 进程内。模型请求由后端发出，浏览器通过 HTTP 提交操作，通过服务器发送事件（SSE）接收进度和回复。

| 模块 | 职责与源码入口 |
| --- | --- |
| Web 工作台 | React 19、TypeScript、Vite 7、Tailwind CSS 4。[界面入口](src/App.tsx)负责页面切换，[会话状态](src/stores/chatStore.ts)维护运行状态，[SSE 客户端](src/lib/sse.ts)解析增量事件 |
| HTTP 接口 | [应用入口](server/app/main.py)管理生命周期、跨域和异常映射。[JWT 中间件](server/app/api/middleware/jwt.py)解析身份，[路由](server/app/api/router.py)处理请求、事件流和文件传输 |
| 业务服务 | [会话服务](server/app/services/conversation.py)管理会话与产物，[消息服务](server/app/services/messages.py)管理消息历史，[附件服务](server/app/services/attachments.py)管理附件，[运行服务](server/app/services/runs.py)单向编排事务、并发、取消、终态与模型上下文重建 |
| 智能体引擎 | [主 Agent 装配](server/app/agent/roles/tutor.py)、[执行层](server/app/agent/execution/)、[模型访问](server/app/agent/llm.py)、[原生工作区工具](server/app/agent/tools/workspace.py)、[MCP](server/app/agent/mcp/) 和[Agent 沙箱后端](server/app/agent/sandbox.py)基于 LangChain、LangGraph 与精简 4 层中间件栈（`ModelCallLimitMiddleware`、`RunExecutionMiddleware`、`ToolErrorMiddleware`、可选 `MCPToolsMiddleware`）。服务层提供初始消息和授权路径，Agent 只单向产出实时事件、完成消息与终态，无需访问 ORM 或数据库 |
| 模型服务（外部） | 上游 OpenAI 兼容模型厂商；Mentorly 在 `server/models.json` 登记厂商连接与模型规格，通过标准 `/v1/chat/completions` 调用 |
| 持久化 | [SQLModel 模型](server/app/models.py)定义用户、画像、会话、消息、运行、附件与知识库元数据。[RunEventBus](server/app/services/run_events.py)只在单进程内存中做实时转发与状态广播，MySQL 消息表是历史与续跑的唯一事实来源。[本地存储](server/app/storage/)保存原件、产物和索引 |

### 模型接入与 Token 口径

| 能力/数据 | 外部上游模型服务 | Mentorly |
|---|---|---|
| 模型注册与目录 | — | [`models.json`](server/models.json) 声明厂商 `base_url`、`api_key` 字面量与各模型能力（`context_window`、`max_output_tokens`、`inputs`、`reasoning` 档位参数映射）；目录不依赖 `/v1/models` 发现；用户选择持久化在 `users.selected_model`，切换不影响已开始运行 |
| 请求编译 | 接收标准 Chat Completions 请求并返回标准响应 | [llm.py](server/app/agent/llm.py) 用标准 `ChatOpenAI`（及通用 `ReasoningChatOpenAI` 思考字段透传）发起请求；按模型声明映射思考档位参数、输出上限字段与 `stream_usage` |
| 上下文与 Token | 响应中返回标准 `usage`（输入、输出、思考与缓存 Token） | [token.py](server/app/agent/token.py) 在运行开始时一次性估算输入 Token 并保存按消息类型（system / tools / user / assistant / tool）的构成；`RunExecutionMiddleware` 读取响应 `usage` 累计输出 Token，写入 `agent_runs` 用量列；与 `input_budget = context_window - max_output_tokens` 对照，超限时以 `context_overflow` 终止 |
| 上下文展示 | — | `context` SSE 事件与 `GET /conversations/{id}/context` 返回最近一次快照（占用、预算、构成占比），持久化在 `conversations.context_snapshot` |

- **模型调用**：Mentorly 通过标准 `ChatOpenAI` 调用当前模型所属厂商的 `base_url`（`model` 为 `upstream_model`、`messages`、`stream_usage`、模型声明的思考参数、可选 `X-Run-ID` 请求头）。
- 知识库嵌入使用 OpenCode Go，由后端直接调用。

### 智能体能力与边界

[主 Agent](server/app/agent/roles/tutor.py) 是对话的唯一入口，直接完成教学、检索、文件操作、Shell 执行、产物生成与验收，不设子智能体角色或委派工具。

权限模型：**当前会话工作区内完全授权，工作区外禁止越权**，所有平台使用同一套应用层工作区约束（不使用 Docker 或宿主机原生沙箱），公共权限规则统一写入 `server/app/agent/prompts/system.md`。Agent 的 Shell 仅获得最小基础进程环境（项目 Python 环境 `bin` 置于 `PATH` 首位并注入 Node 全局模块目录、`HOME`/`TMPDIR` 隔离到工作区，不注入关键密钥）；技能文档列明预装工具链，Agent 直接执行，仅在真实失败后针对性定位，不预检版本、字体或模块路径；`/skills/` 为只读资源。这是应用层行为约束与常见误操作防护，不能防御任意恶意程序，不适合作为不可信多租户的强安全隔离边界。

[Agent 沙箱后端](server/app/agent/sandbox.py)使用会话工作区相对路径管理附件（`attachments/`）、中间文件（`.temp/`）与成品（`output/`），只读挂载技能 `/skills/` 与学习画像 `/memory/`，主 Agent 通过原生工作区工具集（`server/app/agent/tools/workspace.py`）拥有 `ls/read_file/write_file/edit_file/delete/glob/grep/execute/write_todos` 工具，可按配置授权加载 MCP 工具。专业技能统一位于 `server/.agents/skills/`，包含官方文档技能和自定义 `academic-document-style`，由 `prompts/loader.py::load_skills_index` 扫描生成紧凑单行索引并入单一纯字符串系统提示词；普通对话只加载技能元数据，专业文档任务再按需通过 `read_file` 读取 `SKILL.md`（默认 1000 行）与对应格式参考。[画像服务](server/app/services/learner_profile.py)在成功对话结束后根据真实聊天以 `reasoning="off"` 异步增量生成结构化学习画像与知识点图谱，并渲染只读 `/memory/AGENTS.md` 供主 Agent 按需参考；注册和首次读取不进行默认初始化，前端只读展示不提供手填。
## 对话执行流程

一次运行包含两个独立请求。提交成功后，后端在进程内启动后台任务，浏览器拿到运行 ID 后再订阅事件。下面展示正常完成的一轮对话，事件可能在浏览器订阅之前就已经产生。

![对话时序图。保存提问、返回运行 ID、按序订阅进程内事件，回复和时间线写入 MySQL 后推送结束事件](assets/readme/run-sequence.svg)

- **前端串行提交**。后端不为运行提交持有用户锁、会话行锁或唯一占用键；同一会话的重复提交、取消与删除由前端串行协调，取消接口仍按运行归属处理活动任务。
- **断线重连**。浏览器保留最后收到的整数 SSE 事件序号，通过 `after` 续读内存通道。关闭页面不会主动取消任务。通道随运行结束关闭；晚到订阅者由数据库终态补发结束帧，不再重建历史时间线。
- **长对话**。`messages` 表中的 `user/assistant/tool` 行同时承载历史展示和下一轮模型输入；仅最新用户轮展开附件正文，历史轮保留路径引用。上下文裁剪与摘要在单次运行内存中生效，不写回数据库。

| 操作 | 后端行为 |
| --- | --- |
| 发送 `send` | 新增用户消息，按内容块顺序处理文字、图片和文件 |
| 重新生成 `regenerate` | 提交时删除最后一轮旧回答与工具记录，以同一提问重新生成 |
| 继续 `resume` | 从消息库恢复最后一轮未完成的工具调用链继续执行 |
| 停止 | 调用独立的取消接口。已执行的命令和已经写出的文件不会自动回滚 |

## 知识库检索

主 Agent 使用 `search_knowledge` 检索公共语料和当前用户的上传资料，默认返回相似度最高的四个片段及出处。可以用 `scope="public"` 或 `scope="personal"` 限定范围。

![知识库从文件分块到向量检索的流程](assets/readme/knowledge.svg)

个人资料上传时按章节切分，通过 OpenCode Go 嵌入后写入本地 ChromaDB。公共资料由 `server/knowledge_base/manifest.json` 描述，在 `server/` 执行 `uv run python -m app.rag.ingest` 入库。[公共语料与导入说明](server/knowledge_base/README.md)

## 配置参考

[配置加载器](server/app/config/config.py)只读取 `server/config.yaml`；模型注册表加载器 [models.py](server/app/config/models.py) 只读取 `server/models.json`。不从环境变量或 `.env` 读取，也不在代码中写默认值；修改后重启后端。

| 设置 | 说明 |
| --- | --- |
| `database.url` | 业务数据库 |
| `jwt.secret_key` | 至少 32 字节的随机密钥，长期运行时请稳定保存 |
| `models.json` | 独立模型注册表：厂商 `base_url`、`api_key` 与模型列表；所有字段必填，不接受 `default`，文件缺失、字段缺失或格式错误都会阻止启动 |
| `agent.model` | 系统主模型 ID（`models.json` 中的模型 `id`）；用户有效选择优先，未选择或选择失效时使用该模型；启动校验必须存在 |
| `agent.vision.model` | 视觉分析模型 ID；必须存在于 `models.json` 且声明 `image` 输入，启动校验；供 `review` 工具使用，不设总调用次数，每轮最多同时 5 个并发 |
| `rag.api_key`、`rag.base_url`、`rag.model` | 知识库向量模型配置和访问凭据 |
| `search.api_key` | Tavily 联网搜索；留空时不注册联网搜索工具 |
| `security.cors_origins` | 浏览器来源白名单 |

- 可用模型与能力参数由 `server/models.json` 声明；`server/config.yaml` 的 `agent.model` 是系统主模型、`agent.vision.model` 是视觉模型；在前端右下角模型下拉框按厂商分组切换当前用户使用的模型（有效选择持久化在 `users.selected_model`，优先于配置主模型）。Mentorly 每轮通过标准 `ChatOpenAI` 发起请求。
- 运行开始时一次性估算输入 Token 并记录按消息类型的构成；模型响应返回的标准 `usage` 累计写入 `agent_runs`；最近一次上下文快照保存在 `conversations.context_snapshot` 并由 `GET /api/v1/conversations/{id}/context` 与 SSE `context` 事件展示。
- 运行实时事件由 Mentorly 单进程内 `RunEventBus` 保存，按运行结束关闭通道；运行结束后或服务重启后的订阅者由数据库终态补发结束帧。
- `paths.workspace`、`paths.skills`、`paths.logs` 和 `paths.knowledge_base` 的相对路径以 `server/` 为基准。迁移环境时需同时保留数据库和本地文件。
- [Vite](vite.config.ts) 将 `/api`、`/healthz` 和 `/readyz` 代理到 `http://127.0.0.1:9999`。后端换端口后，可从根目录运行 `VITE_API_TARGET=http://127.0.0.1:8888 npm run dev`。

### 可选的文件生成工具

[技能目录](server/.agents/skills/)包含官方文档、表格、课件、图表、语音和视频等任务的说明与脚本，以及自定义 `academic-document-style` Skill（规范、DOCX/PPTX/XLSX/PDF 编写构造器和确定性版式检查 `check_layout.py`）。具体任务可能用到 LibreOffice、Poppler、FFmpeg、Chromium、Kokoro 模型或 HyperFrames。

macOS 和 Ubuntu 22.04+ 可先查看[依赖安装脚本](script/install_system_deps.sh)，确认系统软件和模型下载范围后，在仓库根目录运行以下命令。脚本会使用系统包管理器，并补充前后端依赖。日常启动使用 `uv run --no-sync` 可保留额外安装的 Python 包。

```bash
bash script/install_system_deps.sh
```

### 部署边界

当前服务使用进程内任务和用户级事件广播，建议按单进程运行。后端重启后不会自动重放中断的 Shell 命令。反向代理应允许 SSE 长连接并关闭事件流缓冲。

本地 Shell 的环境过滤和命令检查无法提供操作系统级隔离。对外开放前，请隔离执行环境、限制文件和网络权限、替换开发凭据并收紧跨域配置。使用外部模型、向量服务和搜索工具时，应先确认相关资料允许发送给服务商。

## 接口示例

业务接口统一使用 `/api/v1` 前缀。注册和登录以外的业务请求需要 `Authorization: Bearer <token>`。普通 JSON 响应包含 `code`、`message`，有结果时包含 `data`。成功时 `code` 为 `0`。SSE 与文件下载直接返回流。

| 功能 | 主要接口 |
| --- | --- |
| 账号与画像 | `POST /auth/register`、`POST /auth/login`、`GET /profile`、`GET /learner-profile`（只读） |
| 会话与历史 | `POST /conversations`、`GET /conversations`、`GET /conversations/{conversation_id}/messages` |
| 运行与进度 | `POST /conversations/{conversation_id}/runs`、`GET /runs/{run_id}/events`、`GET /runs/stream`、`POST /runs/{run_id}/cancel` |
| 附件与产物 | `POST /attachments`、`GET /attachments/{attachment_id}/download`、`GET /conversations/{conversation_id}/outputs` |
| 个人知识库 | `POST /knowledge-bases`、`POST /knowledge-bases/{collection_id}/documents`、`POST /knowledge-bases/search` |

以下示例使用已有账号和 `jq`。在同一个 Bash 或 Zsh 终端中登录、创建会话、提问并订阅事件。发起对话会调用已配置的模型。

```bash
api=http://127.0.0.1:9999/api/v1
printf '邮箱: '
read -r email
printf '密码: '
read -rs password
printf '\n'
token=$(jq -n --arg email "$email" --arg password "$password" '{email:$email,password:$password}' |
  curl -fsS "$api/auth/login" -H 'Content-Type: application/json' --data-binary @- |
  jq -er '.data.token')
unset password
auth="Authorization: Bearer $token"

conversation_id=$(curl -fsS -X POST "$api/conversations" -H "$auth" | jq -er '.data.id')
run_id=$(curl -fsS "$api/conversations/$conversation_id/runs" -H "$auth" \
  -H 'Content-Type: application/json' \
  -d '{"action":"send","content":[{"type":"text","text":"用三句话解释 TCP 三次握手。"}],"reasoning":"off"}' |
  jq -er '.data.id')
curl -fsSN "$api/runs/$run_id/events?after=0" -H "$auth"
```

订阅时可见 `progress`、`context`、`thinking`、`message` 等事件，正常结束时会收到 `end` 终态帧。事件 SSE `id` 是单调整数序号，断线后将 `after=0` 中的数字换成最后收到的事件 `id`。请求结构见[聊天协议](server/app/schemas/chat.py)，传输实现见[聊天路由](server/app/api/routes/chat.py)。

## 开发与测试

在根目录运行前端检查。

```bash
npm run typecheck
npm test
npm run build
```

以下命令在 `server/` 下运行。

```bash
uv run --no-sync pytest -q
```

[Agent 评测脚本](server/scripts/eval_agent.py)用于场景评测，评测主模型取 `config.yaml` 的 `agent.model`（密钥直接写在 `server/models.json` 中）。

## 常见问题

| 现象 | 排查方法 |
| --- | --- |
| 后端在启动阶段退出 | 按首条异常检查 JWT 密钥与数据库连接；若配置了 MCP，再检查工具发现 |
| 前端请求报 500 或连接被拒绝 | 先直连后端 `/readyz`，再访问前端同路径。仅前端失败时检查 `VITE_API_TARGET` 和实际端口 |
| 就绪探针正常，但对话失败 | 检查模型 ID、基础地址、密钥与工具调用支持，核对后端日志。主模型未启用时创建运行会返回 503 |
| 事件在最后一次性出现 | 用上面的 `curl -N` 示例直连后端，对比代理路径是否缓冲 SSE |
| 个人知识库没有结果 | 确认文档状态为 `ready`，检查 `server/config.yaml` 中的 `rag.api_key`。公共资料还需先执行语料导入命令 |

## 项目与许可

Mentorly 起源于[团队协作项目](https://github.com/17519109773/software)。当前仓库由 [@coustea](https://github.com/coustea) 继续维护。反馈问题请使用 [Issues](https://github.com/coustea/AI-Agent/issues)，附上复现步骤、运行环境和脱敏日志。

贡献前请阅读 [AGENTS.md](AGENTS.md)，提交时说明影响范围、验证方法和结果。仓库根目录目前未提供项目级许可证。第三方依赖、技能和知识库资料各自适用其许可条款。
