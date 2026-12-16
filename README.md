# Mentorly

Mentorly 是一个 AI 学习工作台。你可以上传课程讲义，围绕原文提问，再把讲解整理成可下载的笔记、课件或练习。一次提问用到的附件留在当前会话，反复查阅的资料可以保存到个人知识库。

![Mentorly 新对话页面，左侧可打开个人知识库和学习画像，中间可添加附件，右上角可查看产物](assets/readme/workbench.png)

*当前前端的实机截图，使用演示用户和空会话数据。*

## 目录

[快速开始](#快速开始) · [第一次使用](#第一次使用) · [系统架构](#系统架构) · [对话执行流程](#对话执行流程) · [知识库检索](#知识库检索) · [配置参考](#配置参考) · [接口示例](#接口示例) · [开发与测试](#开发与测试) · [常见问题](#常见问题) · [项目与许可](#项目与许可)

## 快速开始

以下步骤在本机分别运行前端和后端，Docker Compose 只启动 MySQL 和 Redis。建议在独立的开发环境中使用。Tutor 和 Worker 可以在后端所在的主机上执行 Shell 命令。

### 1. 准备环境

| 依赖 | 用途 |
| --- | --- |
| Git、Node.js 22.12+ 和 npm | 获取源码、运行前端及默认的 AntV 图表服务 |
| Python 3.13 和 [uv](https://docs.astral.sh/uv/getting-started/installation/) | 安装锁定的后端依赖并运行 FastAPI |
| Docker Compose，或已有的 MySQL 和 Redis | 仓库提供 MySQL 8.4 和 Redis 7.4 的本地配置 |
| 支持工具调用的对话模型 | 需要 API 基础地址、模型 ID 和访问密钥。普通文字对话可以先跳过视觉、向量与联网搜索配置 |

```bash
git clone --branch mentorly https://github.com/coustea/AI-Agent.git
cd AI-Agent
npm ci
cd server
uv sync --locked --inexact
docker compose up -d mysql redis
docker compose ps
```

等两个服务就绪后继续。使用已有数据库时，跳过最后两条命令，提前建好目标数据库。后端启动时会创建缺失的表，已有表的字段变更需另行处理。

### 2. 配置后端

在 `server/` 下编辑 [config.yaml](server/config.yaml)。配置文件受 Git 跟踪，请用自己的服务地址和凭据，提交前检查差异。不要使用仓库里已有的密钥。

1. 对照 [docker-compose.yml](server/docker-compose.yml) 核对 `database.url` 的账号、数据库名和端口。MySQL 连接串格式为 `mysql+aiomysql://用户:密码@127.0.0.1:3306/库名`，本地 Redis 可使用 `redis://127.0.0.1:6379/0`。
2. 用下面的片段**替换原有的 `agent.llm` 子段**，保留同级的 `context` 和 `execution`。将示例地址和模型 ID 改成服务商提供的值，核对上下文窗口和输出上限。使用专用协议时按[配置参考](#配置参考)修改 `provider`。
3. 暂时不用独立视觉模型时，将整个 `agent.vision` 子段替换为 `vision: {}`。不用联网搜索时将顶层 `search` 改为 `search: {}`。环境变量传入的非空密钥仍会生效。

```yaml
agent:
  llm:
    provider: openai_compatible
    base_url: https://api.example.com/v1
    model: your-model-id
    api_key: ""
    image_inputs: false
    max_output_tokens: 4096
```

在启动后端的终端执行下面的命令。第一条生成本次开发会话使用的 JWT 签名密钥。换一个密钥后需要重新登录。输入模型密钥时终端不回显。

```bash
export MENTORLY_JWT_SECRET="$(openssl rand -hex 32)"
printf '模型 API Key: '
read -rs MENTORLY_LLM_API_KEY
printf '\n'
export MENTORLY_LLM_API_KEY
uv run --no-sync python -m app.main
```

默认的 [MCP 配置](server/config/mcp.json) 在后端启动时通过 `npx` 加载 AntV 图表服务，首次运行需要能访问 npm。只体验对话时可以将该文件的内容改为 `{"mcpServers": {}}`。

### 3. 检查服务并启动前端

在仓库根目录打开另一个终端。

```bash
curl -fsS http://127.0.0.1:9999/healthz
curl -fsS http://127.0.0.1:9999/readyz
npm run dev
```

两次请求的 `data.status` 应分别为 `ok` 和 `ready`。第二个探针检查 MySQL 和 Redis 的连接，模型调用需要在首次对话中验证。

打开 [学习工作台](http://localhost:5173)，注册账号并登录。后端的 [交互式接口文档](http://127.0.0.1:9999/docs) 和 [OpenAPI 描述](http://127.0.0.1:9999/openapi.json) 可用于单独调试接口。

## 第一次使用

先在「新建对话」里发一条无需附件的问题，确认回答能够逐步显示。刷新页面，检查历史消息是否还在。

> 用一个丢包的例子解释 TCP 为什么需要三次握手。先给我一张三行对照表，再出一道判断题，等我回答后再给解析。

接着可以用同一门课的讲义试一次完整流程。

1. 在「学习画像」填写学习目标、基础和薄弱点，例如「会写 Python，第一次学习计算机网络」。
2. 用「添加附件」上传本节课的 PDF，要求助手根据原文解释术语，并标明对应小节。当前配置限制为每个文件 10 MiB，每条消息最多 5 个附件。
3. 发送「把本轮的例子和错题整理成 `复习笔记.md`，保存到 `output/`」。生成后从右上角「产物」预览或下载文件。
4. 需要在新对话中继续查阅这份讲义时，打开「个人知识库」，新建课程集合并上传文档。等索引就绪后再提问，可明确要求只检索个人资料。

前端支持 Markdown、代码、PDF、Office 文档、图片和音视频预览。制作 PPT、转换 PDF、合成语音或渲染视频还需要对应的[外部工具](#可选的文件生成工具)。

## 系统架构

![系统架构。React 通过 HTTP 和 SSE 连接 FastAPI，业务服务协调 MySQL、Redis、本地存储和智能体引擎](assets/readme/architecture.png)

图中各层表示代码职责。FastAPI、业务服务和智能体引擎运行在同一个 Python 进程内。模型请求由后端发出，浏览器通过 HTTP 提交操作，通过服务器发送事件（SSE）接收进度和回复。

| 模块 | 职责与源码入口 |
| --- | --- |
| Web 工作台 | React 19、TypeScript、Vite 7、Tailwind CSS 4。[界面入口](src/App.tsx)负责页面切换，[会话协调](src/hooks/useRunCoordinator.ts)维护运行状态，[SSE 客户端](src/lib/sse.ts)解析增量事件 |
| HTTP 接口 | [应用入口](server/app/main.py)管理生命周期、跨域和异常映射。[JWT 中间件](server/app/api/middleware/jwt.py)解析身份，[路由](server/app/api/router.py)处理请求、事件流和文件传输 |
| 业务服务 | [会话服务](server/app/services/chat.py)管理历史与产物，[运行服务](server/app/services/runs.py)控制事务、并发和取消，[输入准备](server/app/services/inputs.py)把已授权的附件转换为模型输入 |
| 智能体引擎 | [角色装配](server/app/agent/roles/)、[运行时](server/app/agent/runtime/)和[中间件](server/app/agent/harness/middleware/)基于 LangChain、Deep Agents 与 LangGraph。服务层通过消息、路径和回调提供数据，Agent 无需访问 ORM |
| 持久化 | [SQLModel 模型](server/app/models.py)定义用户、画像、会话、消息、运行、附件与知识库元数据。[Redis 事件流](server/app/services/run_stream.py)支持实时订阅与检查点恢复。[本地存储](server/app/storage/)保存原件、产物和索引 |

### 智能体如何分工

[Tutor](server/app/agent/roles/tutor.py) 是对话入口。它可以直接回答，也可以通过 `task` 工具委派子任务。三个角色复用主模型，分别装配工具、文件权限和中间件。

| 角色 | 典型任务 | 能力边界 |
| --- | --- | --- |
| Tutor | 根据学习画像组织讲解、拆分任务、验收结果 | 可读写工作区并执行命令，独享 `/memory/` 挂载。只能直接调用 `agent.tutor_mcp_tools` 允许的 MCP 工具 |
| [Explorer](server/app/agent/roles/explorer.py) | 查讲义原文、检索知识库、联网查证 | 只读文件与检索工具，无 Shell 和写文件工具 |
| [Worker](server/app/agent/roles/worker.py) | 编写代码、制作课件、生成图表、验证文件 | 可写工作区、执行命令、使用已加载的 MCP 工具。没有长期记忆挂载 |

[角色后端](server/app/agent/runtime/backend.py)把附件和技能分别挂载到 `/attachments/`、`/skills/`，会话内用 `.temp/` 保存中间文件，用 `output/` 交付成品。[画像服务](server/app/services/profile.py)负责在 MySQL 与用户专属的 `/memory/AGENTS.md` 之间同步学习偏好和长期笔记。

## 对话执行流程

一次运行包含两个独立请求。提交成功后，后端在进程内启动后台任务，浏览器拿到运行 ID 后再订阅事件。下面展示正常完成的一轮对话，事件可能在浏览器订阅之前就已经产生。

![对话时序图。保存提问、返回运行 ID、按游标订阅 Redis 事件，回复和时间线写入 MySQL 后推送结束事件](assets/readme/run-sequence.svg)

- **并发控制**。运行服务锁定会话记录，并使用 `AgentRun.active_key` 的唯一约束防止同一会话同时运行多个任务。重复提交可能返回 HTTP 409。
- **断线重连**。浏览器保留最近的 `cursor`，通过 `after` 续读。关闭页面不会主动取消任务。已结束的 Redis 事件流过期后，服务可以从 MySQL 保存的时间线重建回放。
- **长对话**。界面历史和模型上下文分开保存。`context_messages` 用于下一轮，`input_context` 记录上轮输入前的快照。接近输入预算时，[上下文中间件](server/app/agent/harness/middleware/context.py)先裁剪旧工具结果，仍超限时通过[摘要中间件](server/app/agent/harness/middleware/summary.py)压缩历史。

| 操作 | 后端行为 |
| --- | --- |
| 发送 `send` | 新增用户消息，按内容块顺序处理文字、图片和文件 |
| 重新生成 `regenerate` | 复用上次提问和输入快照，重新生成回答 |
| 继续 `resume` | 上次回答未完成时，优先读取匹配该提问的 Redis 检查点，再尝试 MySQL 保存的上下文，均不可用时从原输入重建 |
| 停止 | 调用独立的取消接口。已执行的命令和已经写出的文件不会自动回滚 |

## 知识库检索

[检索工具](server/app/agent/tools/search.py)默认使用 `scope="all"`，也可以只查 `personal` 或 `public`。两类资料有各自的索引和更新方式。

![知识库检索流程。公共资料使用全文索引，个人资料可增加向量检索，工具合并命中片段与出处](assets/readme/knowledge.svg)

**个人知识库**按用户隔离。上传后，[入库服务](server/app/services/knowledge.py)校验文件、按集合去重、提取文本并分块。[个人索引](server/app/storage/personal_kb.py)使用 SQLite FTS5 和 BM25。配置向量模型后，可通过倒数排名融合（RRF）合并关键词和向量检索的排序。纯图片可作为会话附件上传。

**公共知识库**按[数据源清单](server/knowledge_base/sources.yaml)同步。首次检索或清单变化时，[索引模块](server/app/storage/public_kb.py)根据 `manifest.json` 构建或更新本地 SQLite 索引。以下命令在 `server/` 下执行，先预览计划，再只同步算法资料。

```bash
uv run --no-sync python knowledge_base/sync.py --dry-run
uv run --no-sync python knowledge_base/sync.py --only hello-algo
```

完整同步方法、目录和数据来源见[公共知识库说明](server/knowledge_base/README.md)。同步会访问外部仓库，请遵守各资料源的许可条款。

## 配置参考

[配置加载器](server/app/core/config.py)读取 `server/config.yaml`，然后应用下表中的非空环境变量。后端不会自动读取 `.env`。修改后重启后端。

| 设置 | 可覆盖的环境变量 | 说明 |
| --- | --- | --- |
| `database.url`、`redis.url` | `MENTORLY_DB_URL`、`MENTORLY_REDIS_URL` | 业务数据库与运行事件存储 |
| `jwt.secret_key` | `MENTORLY_JWT_SECRET` | 至少 32 字节的随机密钥，长期运行时请稳定保存 |
| `agent.llm.api_key` | `MENTORLY_LLM_API_KEY` | 主模型。`provider`、`base_url`、`model` 仍在 YAML 中设置 |
| `agent.vision.api_key` | `MENTORLY_VISION_API_KEY` | 可选的独立视觉审核模型。主模型能否直接接收图片由 `agent.llm.image_inputs` 控制 |
| `agent.embedding.api_key` | `MENTORLY_EMBEDDING_API_KEY` | 可选的个人知识库向量检索。启用时还要指定 `base_url` 和 `model` |
| `search.api_key` | `MENTORLY_SEARCH_API_KEY` | Tavily 联网搜索 |
| `security.cors_origins` | `MENTORLY_CORS_ORIGINS` | 逗号分隔的浏览器来源白名单 |

- 模型的 `base_url` 填基础地址，去掉尾部的 `/chat/completions`。支持的协议包括 `openai_compatible`、`openai`、`nvidia`、`deepseek`、`minimax`、`dashscope` 和 `llamacpp`。请按实际模型调整 `agent.context.context_window` 和 `agent.llm.max_output_tokens`。
- 当前 YAML 中，运行结束后事件流保留 24 小时，检查点过期时间为 7 天。分别由 `redis.event_ttl_seconds` 和 `redis.checkpoint_ttl_seconds` 控制。
- `paths.workspace`、`paths.skills`、`paths.logs` 和 `paths.knowledge_base` 的相对路径以 `server/` 为基准。迁移环境时需同时保留数据库和本地文件。
- [Vite](vite.config.ts) 将 `/api`、`/healthz` 和 `/readyz` 代理到 `http://127.0.0.1:9999`。后端换端口后，可从根目录运行 `VITE_API_TARGET=http://127.0.0.1:8888 npm run dev`。

### 可选的文件生成工具

[技能目录](server/.agents/skills/)包含文档、表格、课件、图表、语音和视频等任务的说明与脚本。具体任务可能用到 LibreOffice、Poppler、FFmpeg、Chromium、Kokoro 模型或 HyperFrames。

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
| 账号与画像 | `POST /auth/register`、`POST /auth/login`、`GET /profile`、`GET /learner-profile`、`PUT /learner-profile` |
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
  -d '{"action":"send","content":[{"type":"text","text":"用三句话解释 TCP 三次握手。"}]}' |
  jq -er '.data.id')
curl -fsSN "$api/runs/$run_id/events?after=0" -H "$auth"
```

订阅时可见 `progress`、`message` 等事件，正常结束时会收到 `done` 与 `end`。断线后将 `after=0` 中的数字换成最后收到的 `data` JSON 里的 `cursor`。请求结构见[聊天协议](server/app/schemas/chat.py)，传输实现见[聊天路由](server/app/api/routes/chat.py)。

## 开发与测试

在根目录运行前端检查。

```bash
npm run typecheck
npm test
npm run build
```

**后端测试会清空本机 Redis 的 15 号库。** [测试夹具](server/tests/conftest.py)使用固定地址 `redis://127.0.0.1:6379/15`，执行前确认该库专供测试使用。以下命令在 `server/` 下运行。

```bash
uv run --no-sync pytest -q
```

[MySQL 集成测试](server/tests/test_chat_mysql.py)默认跳过。使用专用测试实例并确认账号有创建、删除临时数据库的权限后，可运行 `CHAT_MYSQL_TEST=1 uv run --no-sync pytest -q tests/test_chat_mysql.py`。

[上下文基准脚本](server/scripts/bench_context.py)用于检查长对话处理，[Agent 评测脚本](server/scripts/eval_agent.py)用于场景评测。运行后者之前请检查模型配置与调用费用。

## 常见问题

| 现象 | 排查方法 |
| --- | --- |
| 后端在启动阶段退出 | 按首条异常检查 JWT 密钥、数据库连接、Redis 和 MCP 工具发现。若卡在 AntV，先确认 `npx` 可用，或暂时清空 `mcpServers` |
| 前端请求报 500 或连接被拒绝 | 先直连后端 `/readyz`，再访问前端同路径。仅前端失败时检查 `VITE_API_TARGET` 和实际端口 |
| 就绪探针正常，但对话失败 | 检查模型 ID、基础地址、密钥与工具调用支持，核对后端日志。主模型未启用时创建运行会返回 503 |
| 事件在最后一次性出现 | 用上面的 `curl -N` 示例直连后端，对比代理路径是否缓冲 SSE |
| 个人知识库没有结果 | 确认文档状态为 `ready`，先用原文关键词检索。公共资料还需检查同步生成的 `manifest.json` |

## 项目与许可

Mentorly 起源于[团队协作项目](https://github.com/17519109773/software)。当前仓库由 [@coustea](https://github.com/coustea) 继续维护。反馈问题请使用 [Issues](https://github.com/coustea/AI-Agent/issues)，附上复现步骤、运行环境和脱敏日志。

贡献前请阅读 [AGENTS.md](AGENTS.md)，提交时说明影响范围、验证方法和结果。仓库根目录目前未提供项目级许可证。第三方依赖、技能和知识库资料各自适用其许可条款。
