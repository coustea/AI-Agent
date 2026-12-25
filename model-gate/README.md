# ModelGate

ModelGate 是独立的、按用户隔离的 OpenAI 兼容 LLM 网关。它对外只提供一套聊天参数与模型目录：调用方发送标准字段，网关按模型所属厂商协议编译为上游请求，负责 Provider 凭据、Token 预算、Usage、Call ID 幂等、限流和 API Key 管理。

模型目录只包含配置中登记的文本或多模态回答模型，不自动发现全部上游模型，也不包含嵌入、分类等非回答类型。用户当前模型由网关保存并用于未显式传入 `model` 的聊天请求。

网关不含 `project` 概念：管理接口与 Usage 查询使用 JWT，推理与模型接口使用 API Key；限流与 Usage 按 `user_id` 隔离。

## 分层架构

依赖方向固定为 **router → handler → service → repository → mysql/redis**：

```text
HTTP Client
    │
    ▼
internal/router（Gin 引擎、全局中间件挂载与路由注册）
    │
    ▼
internal/middleware（生命周期、CORS、认证、限流、调用关联头与身份上下文）
    │
    ▼
internal/handler（端点处理器、请求解析、DTO）
    │
    ▼
internal/service（Auth / APIKey / UsageService / ModelService）
    ├── internal/service.ModelService → provider.Compile（按模型 Provider 分派厂商请求编译）
    │   └── internal/metering.ContextBudget / EstimateInputBreakdown
    ├── internal/service.ModelService → internal/metering.UsageRecorder → internal/repository.UsageStore
    ├── internal/service.UsageService → internal/repository.UsageQueryStore
    └── internal/service.ModelService → internal/proxy.NewProxy（httputil.ReverseProxy）→ Upstream
    │
    ▼
internal/repository（接口）
    ├── repository/mysql（MySQL 连接、schema 迁移、GORM/SQL）
    └── repository/redis（固定窗口限流 Lua、当前模型选择）
```

- **Router（`internal/router`）**：组装 Gin 引擎、挂载全局中间件、注册 `/health`、`/api-keys/*` 与 `/v1/*` 路由；不解析请求体，端点处理委托给 handler。
- **Handler（`internal/handler`）**：端点处理器、请求解析、业务转换与错误映射；只依赖 service、`internal/provider` 请求结构、`internal/model` 输出 DTO、`internal/middleware` 身份上下文、`internal/response` 响应写出与日志器，不直接访问 repository。
- **Middleware（`internal/middleware`）**：请求生命周期与异常恢复、访问日志、CORS、调用关联头、JWT/API Key 认证、用户维度限流，以及身份上下文读写。
- **Response（`internal/response`）**：普通 JSON 接口的 `Success`/`Error`（`{code,message,data}` 信封）、聊天协议端点的 `OpenAIError` 与上游错误归一化的唯一写出实现；不依赖业务包，供 handler、middleware、proxy、metering 共用。
- **Service（`internal/service`）**：JWT 验签、API Key 业务、Usage 查询与模型调用编排；不持有 GORM 或 Redis 客户端。
- **Model（`internal/model`）**：`APIKey`、`UsageRecord`、`ReplayResponse`、`RunUsage` 等共享结构和 GORM schema 标签。
- **Repository（`internal/repository`）**：MySQL 数据访问和 Redis 限流/模型选择实现，隐藏 SQL、唯一键判断、事务锁和 Lua 细节。当前模型选择保存在 Redis 键 `model:selection:<userID>`（无 TTL）；Redis 故障时读取当前模型返回 503，选择接口返回 `model selection unavailable`。
- **领域支撑**：`internal/provider` 公开聊天请求结构、按厂商编译请求体并在启动时为每个厂商构建一个共享反向代理；`internal/metering` 上下文预算与 Token 测量、Usage 归一/估算和调用生命周期；`internal/proxy` 通用反向代理（出站头白名单、SSE、上游非 2xx 错误归一化）；`config`、`logger` 基础设施。

## 认证与 API Key

### 1. JWT（管理与 Usage 查询接口）

管理接口与 `/v1/usage/*` 使用外部身份系统签发的 HS256 JWT：

```http
Authorization: Bearer <JWT>
```

- `app.jwt.secret_key` 配置与 Mentorly 一致的签名密钥（环境变量 `MODELGATE_JWT_SECRET`）；缺失时启动失败。
- `sub` 必须是非空 `user_id`，`exp` 必须存在且未过期，`nbf` 若存在也不得晚于当前时间。
- JWT 验签后查询 `users` 表。账号须存在且 `status=1`；注册、登录和账号状态由 Mentorly 维护。

管理接口根路径为 `/api-keys`（无 project 路径）：

- `POST /api-keys`：JSON `name` 与 `expires_in`（秒，0 永久）；`name` 去除首尾空白后必须为 1-100 个字符，`expires_in` 必须为非负且可换算为 Go `time.Duration` 的整数，非法值返回 400。201 返回元数据与仅此一次明文 `api_key`。
- `GET /api-keys` 与 `GET /api-keys/:id` 查询当前用户的元数据。
- `PATCH /api-keys/:id/name` 使用 `{"name":"新名称"}` 修改名称，保留原 Key 和有效期。
- `POST /api-keys/default` 使用 JWT 幂等创建或复用默认 Key。成功返回 200 和 `Cache-Control: no-store`，响应信封的 `data` 为 `{"api_key":"mg_<...>"}`；这是唯一会返回已有默认 Key 明文的管理响应，调用服务仅将其用于当前用户的模型聊天，不得落库或记录。默认 Key 的加密、复用解密和签发均由网关独占完成；重复调用复用有效记录并返回同一明文，撤销后再次申请会创建新的默认 Key。
- `DELETE /api-keys/:id` 撤销本人的 Key 并保留 Usage 审计。越权和不存在均返回 404。
- `GET /v1/usage/runs/:run` 与 `POST /v1/usage/query` 使用同一 JWT 认证；`sub` 决定可查询的用户范围，不按 API Key 过滤。
- 普通 JSON 接口（`/health`、`/api-keys/*`、`GET /v1/models`、`POST /v1/models/select`、`/v1/usage/*`）统一返回 `{code,message,data}` 信封：成功时 `code=0`、`message="ok"`，失败时 `code` 为 HTTP 状态码、`message` 为错误信息、`data=null`；重命名与删除成功也返回 200 信封且 `data=null`。只有聊天协议端点 `POST /v1/chat/completions` 保持 OpenAI 协议：流式与非流式成功体为原始 OpenAI JSON/SSE，错误体为 `{"error":{"message":"...","type":"..."}}`，存在稳定错误码时额外带 `code`。

### 2. API Key（推理与模型目录接口）

```http
Authorization: Bearer mg_<...>
```

- 下游 Key 使用 `mg_` 加 32 字节随机数的无填充 Base64URL。ModelGate 保存前缀与 SHA-256 摘要，默认 Key 同时保存密文。
- `Validate` 同时检查 Key 的摘要、状态、有效期，以及所属用户的启用状态。
- `/v1/chat/completions` 与 `/v1/models` 不接受 JWT、项目服务令牌或 `X-User-ID`；限流与 Usage 按 `user_id` 隔离，不同用户互不影响。
- 用户 Key 撤销或过期后立即拒绝；Usage 记录保留 `user_id + api_key_id`，查询聚合按 `user_id`（Key 轮换后历史 Run 用量仍可读）。

## 数据库契约

ModelGate 与 Mentorly 使用同一 MySQL schema。Mentorly 维护 `users`，ModelGate 负责 `api_keys` 与 `usage_records`，所有 Key 都经网关签发；每个用户的 API Key 仅归属本人，不与其他用户共用。

### `api_keys`

| 列 | 说明 |
|---|---|
| `id` | BIGINT 自增主键 |
| `user_id` | 不透明用户标识，varchar(191)，不建立外部用户表外键 |
| `name` | Key 名称，varchar(100) |
| `key_prefix` | 明文前缀，varchar(20) |
| `key_hash` | SHA-256 十六进制摘要，char(64)，唯一索引 `uniq_api_keys_key_hash` |
| `encrypted_api_key` | 默认 Key 的 AES-256-GCM 密文，仅网关在签发与复用默认 Key 时读写，普通管理接口不返回此列 |
| `status` | smallint，`1` active / `0` revoked |
| `expires_at` | 可空 UTC DATETIME（无小数秒）；为空表示永久 |
| `created_at` | 非空 UTC DATETIME（无小数秒） |

索引：`(user_id, status)` 复合索引 `idx_api_keys_user_status`。表内没有 `project_id`，也不单独建用户凭据表：Key 元数据、摘要与加密明文都在同一行。

仅 ModelGate 配置 `MODELGATE_KEY_ENCRYPTION_KEY` 作为默认 Key 的加密密钥（至少 32 字节，启动时校验），用于加密默认 Key 并在复用请求时解密返回。网关用当前用户行锁串行处理该用户默认 Key 的签发，并按 `v1:<user_id>:<api_key_id>` 绑定密文；只读取当前用户自己的默认记录，已有可正常解密且摘要匹配的记录会复用，否则撤销损坏记录并重新签发。普通手工 Key 只保存摘要。

### `usage_records`

- 写入归属：记录保留 `user_id + api_key_id`（Key 用于 `(api_key_id, call_id)` 幂等与审计）；查询聚合按 `user_id`，覆盖该用户全部 Key；无 `project_id`。
- 幂等唯一约束：`(api_key_id, call_id)`；`call_id` 为空时允许多条记录。
- Run 聚合索引：`(user_id, run_id)`；租约回收索引：`(status, lease_expires_at)`。
- 响应重放使用可空 `replay_json` 快照；普通/不可重放调用不写响应数据。

Schema 变更不提供迁移脚本；开发阶段删除并重建开发数据库后由服务启动自动建表。

## 核心行为

### Chat Completions

1. `RequestLifecycle` 生成请求 ID；`CallHeaders` 校验并回显 `X-Run-ID` / `X-Call-ID`（UTF-8、最多 64 字符，超限 400 且不触达上游）；`RateLimit` 按 `user_id` 限流，Redis 故障时返回 503。
2. `ChatCompletions` 在同一请求体大小上限内把 JSON 解码到固定请求结构：`model`（可省略，使用当前模型）、`messages`、`stream`、`tools`、`tool_choice`、`max_output_tokens`、`temperature`、`top_p`、`reasoning`。`reasoning` 必填且只接受 `off`/`low`/`high`/`max`；缺失、旧伪档位或未知模式返回 400，未声明字段被忽略；非 `identity` 的 `Content-Encoding`、畸形 JSON、尾随 JSON（如 `{} {}`）统一返回 400。
3. `ModelService.Chat` 解析注册模型后按 Provider 分派编译：`max_tokens` 取模型 `output` 与请求 `max_output_tokens` 的较小者，`temperature`/`top_p` 按统一范围夹逼，转发 `tools`/`tool_choice`；`reasoning` 经 Provider 映射为上游思考参数，不接受思考参数的 NVIDIA 模型省略该字段。图片仅在 `vision: true` 的模型上转发；模型不支持显式 `tool_choice` 时在出站前返回 400；缺失/非法 `reasoning` 或非正 `max_output_tokens` 同样返回 400。
4. 输入预算由模型配置的上下文与输出限制计算，超预算返回 `context_length_exceeded`；2xx 响应（包括 `X-Usage-Mode: off` 的直通响应）通过 `X-ModelGate-Context` 暴露上下文事实，非 2xx 不写该头。
5. `UsageRecorder.BeginCall` 在调用上游前写 pending 并做 Call-ID 判定；上游响应由 `ResponseWriter` 归一/估算 Usage，非流式成功可保存有界重放快照，SSE 结束后写入终态。
6. `ReverseProxy` 注入 Provider 凭据并移除客户端认证头；仅配置了 `session_header` 的渠道由网关自动生成会话标识（优先 `X-Run-ID`，否则随机值），不读取或转发客户端的 `X-Session-ID`，也不沿用客户端 `Content-Encoding`。

### Usage

- 估算公式：`input_budget = int(context_window * (1 - safety_ratio)) - max_output_tokens`。
- `GET /v1/usage/runs/:run`（JWT）：按当前 `user_id` 聚合单个 Run（覆盖该用户全部 Key）；缺失时返回零值与 `usage_source=unknown`。
- `POST /v1/usage/query`（JWT）：`{"run_ids":[...]}`，数组去重后单次聚合查询并返回 `{"runs":{run_id:RunUsage}}`；去重后最多 100 个唯一 `run_id`，超限返回 400。
- Usage 状态：`pending`、`completed`、`unknown`；`unknown` 表示调用已结束但无法获得可靠 Usage，绝不为统计伪造零 Token。
- Provider Usage 优先；缺失时仅在正常结束时估算输出并标记 `estimated`；`X-Call-ID` 相同请求在 `(api_key_id, call_id)` 下幂等重放或返回 409 冲突。`X-Usage-Mode: off` 请求不写 Usage、不提供重放，失败重试由调用方负责。

## 配置与启动

要求 Go 1.26+、MySQL、Redis 6+。在 `model-gate/` 目录启动，读取 `config.yaml`（运行基础设施）、`model.json`（回答模型及各自参数）与 `provider.json`（供应商连接）：

```bash
cd model-gate
cp config.example.yaml config.yaml
cp provider.example.json provider.json
# 设置 MySQL 凭据、MODELGATE_JWT_SECRET（或 config.yaml 中 app.jwt.secret_key）、
# MODELGATE_KEY_ENCRYPTION_KEY（至少 32 字节）与各 Provider Key
go run ./cmd/server
```

关键配置：

- `app.server.host/port`：监听地址，示例配置为 `127.0.0.1:9998`；`host` 为空时启动失败。
- `app.jwt.secret_key`：管理接口 JWT 验签密钥（可与 Mentorly 的 JWT 密钥共享）。
- `app.api_key.user_requests_per_minute`：每用户每分钟模型请求额度。
- `app.token.safety_ratio`：输入预算安全比例。
- `database.mysql.*`：与 Mentorly 使用的同一 MySQL schema；`database.redis.*`：限流 Redis。

`/health` 仅返回进程存活。Provider 连接定义见 `provider.example.json`。

## Provider 与模型配置

- `provider.json` 保存厂商名到 `{base_url, api_key}` 的映射（示例见 `provider.example.json`）。`base_url` 与 `api_key` 均支持 `${ENV_NAME}` 展开，空 `api_key` 允许用于本地无鉴权端点；启动时仅对 `model.json` 实际声明的活跃厂商校验 `base_url` 并展开密钥。
- `model.json` 是极简模型目录（不含任何协议参数）：顶层 `default` 显式声明默认模型，`providers.<name>.<model_id>` 仅声明 `context`、`output` 与可选的 `vision: true`（默认 `false`）；公开模型 ID 直接作为发往上游的 `model` 字段，不设别名或 `upstream` 覆盖。工具调用视为所有已登记模型的默认能力。
- `internal/provider/` 按**厂商名**一个文件实现协议差异（`opencode_go.go` 负责 `x-opencode-session` 会话头与 DeepSeek `thinking`+`reasoning_effort` 编译；`nvidia.go` 按模型 ID 查 NIM 协议档案，登记模型映射 `reasoning_effort`，不支持的模型省略或拒绝 `tool_choice`；`provider.go` 汇总厂商表并提供 `Build`）。**不提供隐式通用回落**：新增厂商需新增 `internal/provider/<vendor>.go` 并在 `provider.go` 的 `vendors` 表登记；新增 NVIDIA 模型未登记档案时启动失败，故障修改隔离在单个厂商文件内。每个厂商在启动时共享一个 `internal/proxy` 反向代理与全局 `http.Transport` 连接池。
- 当前目录包含 `opencode-go` 的 `deepseek-v4.1-flash`（默认）与 `deepseek-v4.1-flash-fast`，以及 `nvidia` 的 `nvidia/nemotron-3.5-super-vl-120b-a12b`、`minimaxai/minimax-m3.1-flash` 与 `stepfun-ai/step-5-preview`。NVIDIA 托管 NIM 的 `nvidia/nemotron-3-ultra-550b-a55b` Chat Completions schema 未提供 `tools`/`tool_choice`，无法满足需要工具调用的 Agent 运行，因此不登记；`minimax`/`step` 不支持请求级 `reasoning_effort`，由模型默认推理行为决定。
- NVIDIA 的 `api_key` 必须具备 Public API Endpoints 推理权限；仅有目录读取权限时 `GET /v1/models` 可返回 200，但 `POST /v1/chat/completions` 会返回 `403 Authorization failed`。

### 上下文估算

`POST /v1/context/estimate` 使用 API Key 鉴权，按显式指定模型或用户当前模型计算输入 Token 总数、输入预算、上下文窗口、是否超预算及 6 项语义分桶构成；`breakdown` 包含 `system`/`tools`/`summary`/`user`/`assistant`/`tool_results`。该端点无状态、不调用上游、不写 Usage、不占用请求限流。

## 接口列表

| 接口 | 认证 | 说明 |
|---|---|---|
| `GET /health` | 无 | 进程存活 |
| `POST/GET /api-keys`、`GET/DELETE /api-keys/:id`、`PATCH /api-keys/:id/name`、`POST /api-keys/default` | JWT + 启用账号 | 当前用户的 Key 管理 |
| `POST /v1/chat/completions` | API Key | 统一公开请求，支持 SSE；按用户限流 |
| `GET /v1/models` | API Key | 注册模型的 `id/object/owned_by/vision/context_window/max_output_tokens/input_budget` 与当前模型 |
| `POST /v1/models/select` | API Key | 校验目标已注册并保存当前用户的后续运行模型 |
| `POST /v1/context/estimate` | API Key | 无状态估算输入 Token、分桶构成与预算状态 |
| `GET /v1/usage/runs/:run` | JWT | 单 Run 聚合 Usage |
| `POST /v1/usage/query` | JWT | 批量 Run Usage 聚合 |

普通 JSON 接口统一使用 `{code,message,data}` 信封，`response.Success`/`response.Error` 是唯一成功/失败入口；聊天协议端点 `/v1/chat/completions` 的流式与非流式成功体保持 OpenAI 标准 JSON/SSE（重放保持原成功体），其错误统一为 OpenAI 兼容错误体 `{"error":{"message":"...","type":"..."}}`（有稳定错误码时附加 `code`）。Provider 非 2xx 由代理层转换为同一 OpenAI 错误体和 JSON 响应头，保留 4xx/429/5xx 状态语义（3xx 等转为 502 `upstream_error`），不向客户端透传原始错误头或任意错误形状。SSE 响应头/事件已经写出后发生中断时只能终止连接，不能再追加 JSON。

## 测试

```bash
cd model-gate
gofmt -l .
go vet ./...
go build ./...
go test ./...
go test -race ./...
```

测试覆盖 JWT 验签、API Key 生命周期、按用户限流、Usage 生命周期与租约恢复、幂等重放、SSE 分片/中断/取消、输入预算与 Token 估算、基础请求参数与思考透传、显式模型目录与当前模型选择、统一响应与 Provider 错误归一化、配置与迁移 schema 契约。
