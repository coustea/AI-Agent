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
| Git、Node.js 22.12+ 和 npm | 获取源码、运行前端 |
| Python 3.13 和 [uv](https://docs.astral.sh/uv/getting-started/installation/) | 安装锁定的后端依赖并运行 FastAPI |
| Go 1.26 或更高版本 | 运行 `model-gate/` 中的 ModelGate 网关 |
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

等两个服务就绪后继续。使用已有数据库时，跳过最后两条命令，提前建好目标数据库。ModelGate 与 Mentorly 使用同一个 MySQL schema；后端和 ModelGate 启动时只创建缺失的表，**不会修改已有表结构**；表结构变更不提供迁移脚本，开发环境请直接删除并重建整个数据库。

### 2. 配置后端

在 `server/` 下编辑 [config.yaml](server/config.yaml)。配置文件受 Git 跟踪，请用自己的服务地址和凭据，提交前检查差异。不要使用仓库里已有的密钥。

1. 对照 [docker-compose.yml](server/docker-compose.yml) 核对 `database.url` 的账号、数据库名和端口。MySQL 连接串格式为 `mysql+aiomysql://用户:密码@127.0.0.1:3306/库名`。本地 Redis 仅供 ModelGate 做限流与模型选择，Mentorly 后端运行事件使用进程内内存通道，不再读取 Redis 配置。
2. 先启动同仓库的 [ModelGate](model-gate/README.md)：按其说明准备 `config.yaml`、`model.json` 与 `provider.json` 后执行 `cd model-gate && go run ./cmd/server`。ModelGate 是独立的用户级 LLM 网关，负责显式模型目录、当前模型、按模型自身的请求参数编译、上游 Provider 凭据、Token/Usage 记录与按用户限流；`api_keys` 表与其迁移由 ModelGate 负责，Mentorly 通过用户 JWT 调用网关默认 Key 接口获取当前用户自己的明文，不读取或解密 api_keys 密文。
3. `server/config.yaml` 的 `model_gate.base_url` 填 ModelGate **SDK 基地址**（例如 `http://127.0.0.1:9998/v1`，以 `/v1` 结尾；SDK 自行追加 `/chat/completions`，管理接口从根地址拼接），且 `database.url` 与 ModelGate 的 `database.mysql.database` 指向同一个 MySQL schema。模型目录和当前选择由 ModelGate `model.json` 中显式登记的模型清单提供；每轮运行只发送统一字段，思考模式显式上传，每个模型只使用其自身配置的参数映射。注册提交后由 ModelGate 签发默认 Key，Mentorly 在创建 LLM 客户端时通过用户 JWT 调用 `POST /api-keys/default` 按 `user_id` 获取默认 Key 明文并仅保存在内存，模型调用只使用该 API Key，不使用 JWT。
4. 启动 ModelGate 前在网关终端设置与签发方共享的 `MODELGATE_JWT_SECRET`（供 `/api-keys` 管理接口验签，示例配置要求该变量非空），并设置 `MODELGATE_KEY_ENCRYPTION_KEY`（至少 32 字节随机值）用于网关加密和复用 `api_keys.encrypted_api_key` 中的默认 API Key；Mentorly 不持有该加密密钥。不再需要 `projects.json` 或 `MENTORLY_MODEL_GATE_PROJECT_TOKEN`。
5. `agent.vision.model` 是 `review` 图片分析工具的模型覆盖；留空时当前模型支持视觉则复用，否则回退网关目录中首个支持视觉的模型；不用联网搜索时将顶层 `search` 改为 `search: {}`。环境变量传入的非空密钥仍会生效。

```yaml
model_gate:
  base_url: http://127.0.0.1:9998/v1
  timeout_seconds: 300.0
  max_retries: 8
```

在启动后端的终端执行下面的命令。第一条生成本次开发会话使用的 JWT 签名密钥（Mentorly 登录认证）；换一个密钥后需要重新登录。启动 ModelGate 的终端也需导出 `MODELGATE_JWT_SECRET`，其值须与 `MENTORLY_JWT_SECRET` 相同；该终端还需导出 `MODELGATE_KEY_ENCRYPTION_KEY`（至少 32 字节随机值），仅由网关用于默认 Key 加解密。

```bash
export MENTORLY_JWT_SECRET="$(openssl rand -hex 32)"
export MODELGATE_JWT_SECRET="$MENTORLY_JWT_SECRET"
uv run --no-sync python -m app.main
```

Mentorly 提交用户后用 JWT 调用 `POST /api-keys/default`，由 ModelGate 检查用户状态并在用户行锁下持久化该用户默认 Key 的摘要和密文，同时返回该用户默认 Key 明文供本次注册响应展示；注册响应会一次性返回 `default_api_key`，前端在注册成功弹窗中展示一次。默认 Key 只用于该用户在后端的模型推理、模型目录与视觉调用，不写入前端本地存储；模型目录选择与 Usage 查询使用服务端签发的用户 JWT。加密密钥只由 ModelGate 持有，Mentorly 不读取或解密 api_keys 密文；每个用户的 API Key 相互独立、互不共用；Mentorly 不提供「API 密钥」管理面板或 `/api/v1/api-keys` 路由，Key 的创建/重命名/撤销/列表属于 ModelGate 的 JWT 管理接口，限流与 Usage 只按 `user_id` 计算，不同用户相互隔离。

即使加密或 Key 写入暂时失败，注册仍会成功（网关事务失败会回滚 Key 写入）；首次模型请求会补建默认 Key。任何情况下都不会回退到其他用户或项目的凭据。

可选 MCP Server 在 `server/config/mcp.json` 中声明；该文件不存在时不会加载任何 MCP，可直接体验对话。

### 3. 检查服务并启动前端

在仓库根目录打开另一个终端。

```bash
curl -fsS http://127.0.0.1:9999/healthz
curl -fsS http://127.0.0.1:9999/readyz
npm run dev
```

两次请求的 `data.status` 应分别为 `ok` 和 `ready`。第二个探针检查 MySQL 的连接，模型调用需要在首次对话中验证；Redis 仅由 ModelGate 用于限流与模型选择。

打开 [学习工作台](http://localhost:5173)，注册账号并登录。后端的 [交互式接口文档](http://127.0.0.1:9999/docs) 和 [OpenAPI 描述](http://127.0.0.1:9999/openapi.json) 可用于单独调试接口。

本地开发也可以用统一脚本一次管理三个服务（ModelGate `9998`、后端 `9999`、Vite `5173`）：

```bash
./script/dev-services.sh start     # 按依赖顺序启动并等待健康检查
./script/dev-services.sh stop      # 按相反顺序停止
./script/dev-services.sh restart   # 重启全部
./script/dev-services.sh status    # 查看 PID、端口与 HTTP 状态
```

脚本不再签发或管理项目级服务令牌；启动 ModelGate 前须导出 `MODELGATE_JWT_SECRET`（若配置中使用占位符）与 `MODELGATE_KEY_ENCRYPTION_KEY`（仅网关读取）。日志和 PID 保存在未跟踪的 `.dev-services/` 目录。也可在命令后加 `gateway`、`backend` 或 `frontend` 只操作单个服务。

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
| 业务服务 | [会话服务](server/app/services/chat.py)管理历史与产物，[运行服务](server/app/services/runs.py)单向编排事务、并发、取消、终态与模型上下文重建，[账号服务](server/app/services/account.py)负责账号认证与默认 Key 获取 |
| 智能体引擎 | [角色装配](server/app/agent/roles/)、[执行层](server/app/agent/execution/)、[模型访问](server/app/agent/llm.py)、[MCP](server/app/agent/mcp/) 和[Agent 沙箱后端](server/app/agent/sandbox.py)基于 LangChain、Deep Agents 与 LangGraph。服务层提供初始消息和只读工具桥，Agent 只单向产出实时事件、完成消息与终态，无需访问 ORM 或数据库 |
| 模型网关 | [ModelGate](model-gate/README.md) 是 Go 服务，负责显式模型目录与每个模型自身的请求参数、由网关计算的输入预算、模型路由与 Usage 持久化/聚合，并通过 HTTP 与 Mentorly 解耦；Mentorly 只调用并展示，不本地累计或持久化 Usage |
| 持久化 | [SQLModel 模型](server/app/models.py)定义用户、画像、会话、消息、运行、附件与知识库元数据。[RunStreamHub](server/app/services/runs.py)只在单进程内存中做实时转发与状态广播，MySQL 消息表是历史与续跑的唯一事实来源。[本地存储](server/app/storage/)保存原件、产物和索引 |

### 模型网关职责与 Usage 口径

| 能力/数据 | ModelGate | Mentorly |
|---|---|---|
| 模型目录、当前模型与能力 | `GET /v1/models` 返回显式登记模型、当前模型与每模型能力，`POST /v1/models/select` 保存选择 | 前端直接读取目录；运行启动时读取一次目录快照并固定当前模型与能力，切换不影响已开始运行 |
| 请求编译与预算 | ModelGate 按 `model.json` 中每个模型自身声明的参数编译请求并计算输入预算 | 调用方只发送统一字段与必填规范 `reasoning`（`off`/`low`/`high`/`max`）；缺失、旧伪档位、旧 `llm_options` 与未知字段被拒绝 |
| 上下文水位与压缩 | 成功响应头 `X-ModelGate-Context` 返回 `input_tokens` / `input_budget` / `context_window` 与分桶信息，Token 计数与预算由 ModelGate 唯一持有 | `MainContextMiddleware` 按 SSE 上下文水位执行工具结果清理与历史摘要，摘要复用当前模型 |
| 模型参数与 Provider 连接 | `model.json` 中每个模型的自身参数配置、`provider.json` 与上游凭据 | 只发送统一字段，不接触 Provider 连接或厂商参数 |
| Usage 归一化、持久化与聚合 | `usage_records` 唯一数据源 | 当前不调用 `/v1/usage/*`，不在本地聚合或持久化 Usage；`RunResp` / `MessageResp` 不承载用量字段 |

- **模型调用**：每个物理 `/v1/chat/completions` 请求携带真实 HTTP Header `X-Run-ID`、唯一 `X-Call-ID`（重试生成新 `X-Call-ID`，响应回显并校验）；图片分析工具调用携带 `X-Usage-Mode: off`。需要会话头的渠道由 ModelGate 根据 Run ID 自动生成内部值，客户端不管理渠道私有头。请求体只携带统一字段与前端显式选择的 `reasoning`；ModelGate 对模型自身参数缺失或未知模式 fail-closed，不静默省略关闭字段。
- **上下文压缩**：ModelGate 返回的 `model_gate_context` 是唯一水位来源；`MainContextMiddleware` 在预算占用达到配置的清理比例时替换旧工具结果，达到摘要比例或超预算时保留配置数量的最近消息并在安全边界前生成摘要；阈值、保留条数与 `0`（禁用）均由 `server/config.yaml` 的 `agent.context` 配置。摘要只影响本次运行图状态，不写数据库快照或派生文件。
- **Usage**：当前 Mentorly 不解析、不汇总、不持久化模型用量；Usage 记录与查询由 ModelGate 负责。
- **Gateway 端点**：Mentorly 使用 `GET /v1/models`、`POST /v1/models/select`、`POST /v1/context/estimate`、`POST /v1/chat/completions`（均使用用户 API Key）与 `POST /api-keys/default`（用户 JWT）。
- **模型切换**：前端直接消费 ModelGate 目录与当前模型；选择由网关按用户保存，切换只影响后续运行，已开始的运行使用提交时固定的模型。
- **用户 API Key**：每个用户在创建时自动获得一把默认 ModelGate API Key（注册响应一次性返回明文，摘要与加密明文写入 `api_keys` 表同一行；`api_keys` 表由 ModelGate 管理，Mentorly 只能通过用户 JWT 调用网关默认 Key 接口获取当前用户的明文 Key，不能读取或解密该表密文）。Mentorly 不提供 Key 管理面板与 `/api/v1/api-keys` 路由；Key 列表/创建/重命名/撤销属于 ModelGate 的 JWT 管理接口。每个用户的 API Key 仅归属本人，模型调用按用户识别，ModelGate 限流与 Usage 聚合只按 `user_id`，不同用户相互隔离。
- 知识库嵌入使用 OpenCode Go，由后端直接调用。

### 智能体如何分工

[Tutor](server/app/agent/roles/tutor.py) 是对话入口。它可以直接回答，也可以通过 `task` 工具委派真正独立的大块子任务。三个角色复用主模型与同一会话工作区；Tutor 与 Worker 拥有完整的读写、Shell 执行与文件工具权限，Explorer 为只读研究角色。

| 角色 | 典型任务 | 业务边界 |
| --- | --- | --- |
| Tutor | 根据学习画像组织讲解、拆分任务、验收结果 | 以只读方式独占 `/memory/` 中的自动生成画像。仅在 `agent.mcp.allow.tutor` 授权时可按需加载 MCP 工具 |
| [Explorer](server/app/agent/roles/explorer.py) | 查讲义原文、检索知识库、联网查证 | 只读访问工作区与只读技能，仅提供 `ls/read_file/glob/grep` 及检索与联网工具，不可写入或执行 Shell；MCP 工具按角色授权按需加载 |
| [Worker](server/app/agent/roles/worker.py) | 编写代码、制作课件、生成图表、验证文件 | 与 Tutor 同权；MCP 工具按角色授权按需加载；没有长期记忆挂载 |

权限模型：**当前会话工作区内完全授权，工作区外禁止越权**，所有平台使用同一套应用层工作区约束（不使用 Docker 或宿主机原生沙箱），公共权限规则统一写入 `server/app/agent/prompts/system.md` 的共享段，由 loader 按角色装配给三个角色。Agent 的 Shell 仅获得最小基础进程环境（项目 Python 环境 `bin` 置于 `PATH` 首位并注入 Node 全局模块目录、`HOME`/`TMPDIR` 隔离到工作区，不注入关键密钥）；技能文档列明预装工具链，Agent 直接执行，仅在真实失败后针对性定位，不预检版本、字体或模块路径；`/skills/` 为只读资源。这是应用层行为约束与常见误操作防护，不能防御任意恶意程序，不适合作为不可信多租户的强安全隔离边界。

[角色沙箱后端](server/app/agent/sandbox.py)把附件和技能分别挂载到 `/attachments/`、`/skills/`，会话内用 `.temp/` 保存中间文件，用 `output/` 交付成品。专业技能统一位于 `server/.agents/skills/`，包含官方文档技能和自定义 `academic-document-style`，通过同一个只读 `/skills/` 挂载由现有 `SkillsMiddleware` 渐进发现；普通对话只加载技能元数据，专业文档任务再按需读取 `SKILL.md` 与对应格式参考，字体与排版规范不在运行时或配置文件中维护。[画像服务](server/app/services/learner_profile.py)在成功对话结束后根据真实聊天异步增量生成结构化学习画像与知识点图谱，并渲染只读 `/memory/AGENTS.md` 供 Tutor 参考；注册和首次读取不进行默认初始化，前端只读展示不提供手填。

## 对话执行流程

一次运行包含两个独立请求。提交成功后，后端在进程内启动后台任务，浏览器拿到运行 ID 后再订阅事件。下面展示正常完成的一轮对话，事件可能在浏览器订阅之前就已经产生。

![对话时序图。保存提问、返回运行 ID、按序订阅进程内事件，回复和时间线写入 MySQL 后推送结束事件](assets/readme/run-sequence.svg)

- **并发控制**。运行服务锁定会话记录，并使用 `AgentRun.active_key` 的唯一约束防止同一会话同时运行多个任务。重复提交可能返回 HTTP 409。
- **断线重连**。浏览器保留最后收到的整数 SSE 事件序号，通过 `after` 续读内存通道。关闭页面不会主动取消任务。通道随运行结束关闭；晚到订阅者由数据库终态补发结束帧，不再重建历史时间线。
- **长对话**。`messages` 表中的 `user/assistant/tool` 行同时承载历史展示和下一轮模型输入；仅最新用户轮展开附件正文，历史轮保留路径引用。上下文裁剪与摘要在单次运行内存中生效，不写回数据库。

| 操作 | 后端行为 |
| --- | --- |
| 发送 `send` | 新增用户消息，按内容块顺序处理文字、图片和文件 |
| 重新生成 `regenerate` | 提交时删除最后一轮旧回答与工具记录，以同一提问重新生成 |
| 继续 `resume` | 从消息库恢复最后一轮；框架 `PatchToolCallsMiddleware` 仅在模型请求前内存补齐中断遗留的悬空工具调用，不污染数据库 |
| 停止 | 调用独立的取消接口。已执行的命令和已经写出的文件不会自动回滚 |

## 知识库检索

Tutor 和 Explorer 使用 `search_knowledge` 检索公共语料和当前用户的上传资料，默认返回相似度最高的四个片段及出处。可以用 `scope="public"` 或 `scope="personal"` 限定范围。

![知识库从文件分块到向量检索的流程](assets/readme/knowledge.svg)

个人资料上传时按章节切分，通过 OpenCode Go 嵌入后写入本地 ChromaDB。公共资料由 `server/knowledge_base/manifest.json` 描述，在 `server/` 执行 `uv run python -m app.rag.ingest` 入库。[公共语料与导入说明](server/knowledge_base/README.md)

## 配置参考

[配置加载器](server/app/core/config.py)读取 `server/config.yaml`，然后应用下表中的非空环境变量。后端不会自动读取 `.env`。修改后重启后端。

| 设置 | 可覆盖的环境变量 | 说明 |
| --- | --- | --- |
| `database.url` | `MENTORLY_DB_URL` | 业务数据库 |
| `jwt.secret_key` | `MENTORLY_JWT_SECRET` | 至少 32 字节的随机密钥，长期运行时请稳定保存 |
| `agent.vision.model` | - | 可选的 `review` 图片分析模型覆盖；留空时当前模型支持视觉则复用当前模型，否则回退网关目录中首个支持视觉的模型。`review` 不设总调用次数，每轮所有角色合计最多同时 5 个并发 |
| `rag.base_url`、`rag.model` | `OPENCODE_API_KEY` | 知识库向量模型配置和访问凭据 |
| `search.api_key` | `MENTORLY_SEARCH_API_KEY` | Tavily 联网搜索 |
| `security.cors_origins` | `MENTORLY_CORS_ORIGINS` | 逗号分隔的浏览器来源白名单 |

- `model_gate.base_url` 填 ModelGate SDK 基地址（如 `http://127.0.0.1:9998/v1`，必须以 `/v1` 结尾）；模型目录、当前选择和每个模型的请求参数由 ModelGate 拥有，模型通过 `model-gate/model.json` 的 `default` 与 `providers` 清单登记（`vision/context/output` 由网关声明），Provider 连接位于 `provider.json`。Mentorly 在运行提交时读取完整目录快照，按 `vision` 分别使用多模态或纯文本消息构建函数，并只发送统一字段与前端必填规范 `reasoning`（`off`/`low`/`high`/`max`）；`database.url` 与 ModelGate 指向同一个 MySQL schema。
- 运行实时事件由 Mentorly 单进程内 `RunStreamHub` 保存，按运行结束关闭通道；运行结束后或服务重启后的订阅者由数据库终态补发结束帧。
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

在 `model-gate/` 下运行 Go 网关检查。

```bash
gofmt -l .
go vet ./...
go test -race ./...
```

[Agent 评测脚本](server/scripts/eval_agent.py)用于场景评测，模型能力、上下文预算与输出限制来自 ModelGate 目录快照，脚本只覆盖少量评测用应用策略（模型调用上限与工具保留条数）。运行前设置 `MODELGATE_EVAL_API_KEY` 为实际评测账号的网关 Key，评测 Usage 计入该账号。

## 常见问题

| 现象 | 排查方法 |
| --- | --- |
| 后端在启动阶段退出 | 按首条异常检查 JWT 密钥与数据库连接；若配置了 MCP，再检查工具发现 |
| 前端请求报 500 或连接被拒绝 | 先直连后端 `/readyz`，再访问前端同路径。仅前端失败时检查 `VITE_API_TARGET` 和实际端口 |
| 就绪探针正常，但对话失败 | 检查模型 ID、基础地址、密钥与工具调用支持，核对后端日志。主模型未启用时创建运行会返回 503 |
| 事件在最后一次性出现 | 用上面的 `curl -N` 示例直连后端，对比代理路径是否缓冲 SSE |
| 个人知识库没有结果 | 确认文档状态为 `ready`，检查后端环境中的 `OPENCODE_API_KEY`。公共资料还需先执行语料导入命令 |

## 项目与许可

Mentorly 起源于[团队协作项目](https://github.com/17519109773/software)。当前仓库由 [@coustea](https://github.com/coustea) 继续维护。反馈问题请使用 [Issues](https://github.com/coustea/AI-Agent/issues)，附上复现步骤、运行环境和脱敏日志。

贡献前请阅读 [AGENTS.md](AGENTS.md)，提交时说明影响范围、验证方法和结果。仓库根目录目前未提供项目级许可证。第三方依赖、技能和知识库资料各自适用其许可条款。
