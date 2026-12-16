# ModelGate

ModelGate 是一个基于 Go 与 Gin 的 OpenAI Chat Completions 兼容网关。它复用 Mentorly 的用户体系与 JWT，按用户管理多个 API Key，按用户维度做 Redis 限流，并统一维护模型能力规格、上下文 Token 估算与模型调用 Usage 计量。

## 功能特性

- **用户身份复用**：ModelGate 不提供注册登录，只验证 Mentorly 签发的 HS256 JWT（`Authorization: Bearer <jwt>`），并以 `users` 表作为用户身份唯一来源。
- **用户级 API Key**：每个用户可创建多个 API Key，必须填写名称与有效期（秒，`0` 表示永久）；完整明文仅在创建时返回一次，数据库只保存 SHA-256 摘要。
- **Key 管理接口**：`POST /api-keys`、`GET /api-keys`、`GET /api-keys/:id`、`DELETE /api-keys/:id`，全部需要 Mentorly JWT，且只能操作当前用户自己的 Key。
- **用户维度限流**：同一用户的所有 API Key 共用一份额度，不同用户独立计数；限流标识为稳定的 `user_id`，仅模型调用接口消耗额度。
- **模型规格管理**：`models.json` 统一维护每个模型的 `context_window`、`max_output_tokens`、`tokenizer`、视觉与工具能力，以及对应供应商；模型上下文窗口以 ModelGate 为唯一数据来源。
- **Token 估算接口**：`POST /v1/tokenize` 估算消息、工具定义与多模态输入 Token，并显式标记估算方式与固定媒体口径。
- **模型规格查询接口**：`GET /v1/models/spec?model=...` 返回模型客观规格，调用端不再重复维护模型能力配置。
- **统一模型路由**：`POST /v1/chat/completions` 按请求体 `model` 路由到模型规格指定的供应商；网关强制注入或收敛 `max_tokens`，流式请求自动启用 `stream_options.include_usage`。
- **统一 Usage**：解析并归一化供应商返回的 `usage`（`prompt_tokens`/`completion_tokens`/`total_tokens`）；供应商未返回时用模型 Tokenizer 估算，并在 `usage.usage_source` 中区分 `provider` 与 `estimated`。非流式响应补充 `usage`；SSE 在 `[DONE]` 前补充标准 usage 分片，上游异常中断时仍按已收到内容估算并记录。
- **Usage 记录**：每次成功模型调用的请求 ID、可信用户、API Key、模型、供应商、Token 与来源写入 MySQL `usage_records`，不保存 Prompt 或输出正文；通过有界队列与批量写入降低高并发写库开销。
- **上游密钥隔离**：客户端 `Authorization`、`Cookie`、`X-Api-Key`、`Proxy-Authorization`、`X-Forwarded-For` 等请求头不会转发给上游。
- **流式响应**：支持 SSE，代理立即刷新数据；客户端断开时同步取消上游请求。
- **错误透传**：上游返回的 4xx、5xx 状态码和响应体原样透传；仅传输层失败由网关返回 502。
- **结构化日志**：Zap 统一接管应用、Gin 与标准库日志，按大小轮转，并为每个请求生成 `X-Request-ID`；访问日志记录 `user_id`、`api_key_id` 与实际路由的 `provider`，不记录明文 Key。
- **启动校验**：配置、JWT 密钥长度、供应商 URL、模型规格与供应商引用、MySQL/Redis 连通性均在启动阶段检查；启动时只迁移网关自有的 `api_keys`、`usage_records` 表。

## 架构

```text
Client / Agent → Logger(log) → Recovery(log) → CORS()
  ├─ GET    /health                     → Health
  ├─ POST   /api-keys                   → JWTAuth(Mentorly) → Create
  ├─ GET    /api-keys                   → JWTAuth(Mentorly) → List
  ├─ GET    /api-keys/:id               → JWTAuth(Mentorly) → Get
  ├─ DELETE /api-keys/:id               → JWTAuth(Mentorly) → Delete
  ├─ GET    /v1/models/spec             → APIKeyAuth → UseOpenAIErrors → ModelSpec
  ├─ POST   /v1/tokenize                → APIKeyAuth → UseOpenAIErrors → Tokenize
  └─ POST   /v1/chat/completions        → APIKeyAuth → UseOpenAIErrors → RateLimit → ChatCompletions
                                                │
                                                ├─ 按 model 查询模型规格与供应商
                                                ├─ 注入/收敛 max_tokens 与 stream_options.include_usage
                                                ├─ ReverseProxy（非流式/SSE 转发）
                                                ├─ 解析或估算 Usage 并回写/补充分片
                                                └─ 异步批量写入 usage_records
```

### JWT 认证流程（管理接口）

1. 读取 `Authorization: Bearer <token>`。
2. 使用 `golang-jwt/jwt/v5` 校验 HS256 签名、有效期（必须包含 `exp`），拒绝其他算法。
3. 从 `sub` 获取 Mentorly 用户 UUID；不信任请求体或查询参数中的用户 ID。
4. 查询 MySQL `users` 表（只读），用户不存在返回 401，`status != 1` 返回 403。
5. 将可信身份写入 Gin Context，后续处理只读取该身份。

ModelGate 与 Mentorly 共享同一份 HS256 验证密钥，密钥通过部署配置或环境变量提供，代码中不硬编码。

### API Key 生命周期

- 生成：`crypto/rand` 生成 32 字节随机数据，Base64 URL 编码后加前缀 `mg_`，完整 Key 共 46 个字符；`key_prefix` 为 `mg_` + 前 8 个随机字符。
- 存储：数据库只保存 `SHA-256(完整 Key)` 的十六进制摘要（64 字符），明文仅在创建响应中出现一次。
- 校验：计算请求 Key 的 SHA-256 → 查询 `api_keys` 中 `status=ACTIVE` 且摘要匹配的记录 → 检查 `expires_at` 未过期 → 查询 `users` 且 `status=1` → 得到 `{user_id, username, api_key_id}`。
- 撤销：`DELETE` 将 `status` 置为 `REVOKED` 并保留记录；下次模型调用立即失效。

### 用户限流流程

- 顺序：`APIKeyAuth → UseOpenAIErrors → RateLimit → ChatCompletions → 上游`。
- Redis Key：`ratelimit:user:<user_id>`；同一用户的不同 API Key 共用计数器，不同用户独立。
- 算法：Redis Lua 脚本原子完成额度检查、计数与过期时间设置（固定时间窗口，窗口 60 秒，额度由 `app.api_key.user_requests_per_minute` 配置）。
- 超限返回 429 并设置 `Retry-After`；Redis 故障或计数脏数据返回 503，且不会转发到上游；缺少认证身份返回 401。
- Token 估算与模型规格查询不消耗模型调用额度。

### Token 估算与 Usage 计量

- Tokenizer 由模型规格的 `tokenizer` 字段选择；当前支持 `heuristic`（ASCII 约 4 字符 1 Token、非 ASCII 约 1.5 Token 的显式估算，并复用消息模板基础开销、工具调用参数、工具 JSON Schema 计数）。
- 未知模型返回 `model not found`；未实现的 Tokenizer 返回 `tokenizer is not supported for this model`，不会伪造结果。
- 图片按固定 `1024` Token 估算并标记 `media.exact=false`；模型 `supports_vision=false` 或输入音频/视频时返回能力不足错误。
- 上游 Usage 统一归一化为 `prompt_tokens`、`completion_tokens`、`total_tokens`，保留供应商原有明细字段并添加 `usage_source`（`provider` 或 `estimated`）；估算来源同时附带 `estimation_method`。
- 流式请求自动设置 `stream_options.include_usage=true`；供应商未返回 usage 时在 `data: [DONE]` 前注入 `choices=[]` 的标准 usage 分片，估算值标记 `estimated`。
- Usage 记录只保存计量元数据：`request_id`、`user_id`、`api_key_id`、`model`、`provider`、三项 Token、`usage_source` 与 UTC 创建时间。

### MySQL 与 Redis 职责

- MySQL：读取 Mentorly `users` 表（只读，不迁移、不修改）；持久化 ModelGate `api_keys` 与 `usage_records` 表。
- Redis：只负责用户维度限流计数，不保存 API Key 明文。

## 环境要求

| 依赖 | 版本 / 说明 |
| --- | --- |
| Go | 1.26 或更高版本 |
| MySQL | 可访问 Mentorly 的 `users` 表；网关启动时只创建 `api_keys`、`usage_records` 表 |
| Redis | 6.0 或更高版本，用于用户限流计数 |
| 上游服务 | 任意兼容 OpenAI Chat Completions 的 HTTP(S) 服务 |
| Mentorly | 用户体系与 JWT 签发方，需共享 JWT 签名密钥 |

## 快速开始

### 1. 进入项目目录

本仓库位于 `software/model-gate/`，与 Mentorly 后端 `server/` 并列：

```bash
cd model-gate
```

### 2. 准备配置

```bash
cp provider.example.json provider.json
# 仓库已提供 models.json，可直接编辑；新增模型可参考 models.example.json
```

启动前至少修改以下内容：

- `config.yaml`：替换 `app.jwt.secret_key`（与 Mentorly 的 `jwt.secret_key` / `MENTORLY_JWT_SECRET` 相同，至少 32 字节），或通过环境变量 `MODELGATE_JWT_SECRET` 注入。
- `config.yaml`：填写可访问 Mentorly 数据库的 MySQL 连接信息。
- `provider.json`：填入供应商名称、`base_url` 与 `api_key`；该文件已被 `.gitignore` 忽略。
- `models.json`：为每个允许调用的模型配置 `provider`、`context_window`、`max_output_tokens`、`tokenizer`、`supports_vision`、`supports_tools`；`provider` 必须存在于 `provider.json`。

网关从**当前工作目录**读取 `config.yaml`、`provider.json`、`models.json`，请在 `model-gate/` 目录下启动。

### 3. 启动依赖

确保 MySQL 中有 Mentorly 的 `users` 表和有效用户，Redis 可连接。

### 4. 启动网关

```bash
go run ./cmd/server
```

监听地址由 `app.server.host` 和 `app.server.port` 决定，仓库配置为 `127.0.0.1:9090`。

### 5. 健康检查与管理 API Key

```bash
curl -sS http://127.0.0.1:9090/health
```

管理接口使用 Mentorly 登录后得到的 JWT，不使用 API Key：

```bash
export MENTORLY_JWT='<Mentorly 签发的 JWT>'

# 创建 Key（expires_in 为秒，0 表示永久）
curl -sS -X POST http://127.0.0.1:9090/api-keys \
  -H "Authorization: Bearer ${MENTORLY_JWT}" \
  -H 'Content-Type: application/json' \
  -d '{"name":"开发环境","expires_in":0}'
```

创建响应中的 `data.api_key` 是唯一一次返回的完整明文 Key。

### 6. 查询模型规格与估算 Token

```bash
export MODELGATE_API_KEY='mg_...'

curl -sS 'http://127.0.0.1:9090/v1/models/spec?model=nvidia%2Fnemotron-3.5-super-vl-120b-a12b' \
  -H "Authorization: Bearer ${MODELGATE_API_KEY}"

curl -sS -X POST http://127.0.0.1:9090/v1/tokenize \
  -H "Authorization: Bearer ${MODELGATE_API_KEY}" \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "nvidia/nemotron-3.5-super-vl-120b-a12b",
    "messages": [
      {"role": "system", "content": "你是一个 AI 助手"},
      {"role": "user", "content": "解释 Go GMP 调度模型"}
    ]
  }'
```

### 7. 调用模型

```bash
curl -sS http://127.0.0.1:9090/v1/chat/completions \
  -H "Authorization: Bearer ${MODELGATE_API_KEY}" \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "nvidia/nemotron-3.5-super-vl-120b-a12b",
    "messages": [{"role": "user", "content": "你好"}]
  }'
```

流式调用设置 `"stream": true` 并使用 `curl -N`。

## 配置

### config.yaml

配置文件使用 Viper 严格解码：**未知字段会导致启动失败**。修改配置后需要重启服务。

| 配置项 | 类型 | 示例值 | 必填 | 说明 |
| --- | --- | --- | --- | --- |
| `app.server.host` | string | `127.0.0.1` | 是 | HTTP 监听地址，不能为空 |
| `app.server.port` | int | `9090` | 是 | HTTP 监听端口，范围 1–65535 |
| `app.jwt.secret_key` | string | 占位值 | 是 | 与 Mentorly 共享的 HS256 验证密钥，trim 后至少 32 字节；可用环境变量 `MODELGATE_JWT_SECRET` 覆盖 |
| `app.api_key.user_requests_per_minute` | int | `60` | 否 | 每个用户每分钟的模型请求额度，必须为正整数；同一用户所有 Key 共用 |
| `app.log.*` | - | - | 是 | 日志级别、路径与轮转参数（`level`、`path`、`max_size`、`max_backups`、`max_age`、`compress`） |
| `database.mysql.*` | - | - | 是 | MySQL 连接与连接池配置 |
| `database.redis.*` | - | - | 是 | Redis 地址、DB 与连接池配置 |

JWT 密钥共享方式：为 Mentorly 设置 `MENTORLY_JWT_SECRET`，为 ModelGate 设置 `MODELGATE_JWT_SECRET` 为相同值；不要提交真实密钥。

### provider.json

```json
{
  "nvidia": {
    "base_url": "https://integrate.api.nvidia.com/v1",
    "api_key": "YOUR_UPSTREAM_API_KEY"
  }
}
```

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| 顶层键名 | string | 是 | 供应商名称，不能为空或包含首尾空白 |
| `base_url` | string | 是 | 上游 API 根地址，只接受 `http`/`https`，不能以 `/chat/completions` 结尾 |
| `api_key` | string | 否 | 上游 Bearer 密钥；为空时不向上游发送 `Authorization` |

### models.json

```json
{
  "nvidia/nemotron-3.5-super-vl-120b-a12b": {
    "provider": "nvidia",
    "context_window": 204800,
    "max_output_tokens": 32768,
    "tokenizer": "heuristic",
    "supports_vision": true,
    "supports_tools": true
  }
}
```

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| 顶层键名 | string | 是 | 模型 ID，请求体 `model` 必须精确匹配且无首尾空白 |
| `provider` | string | 是 | 必须引用 `provider.json` 中已配置的供应商 |
| `context_window` | int | 是 | 模型上下文窗口，必须大于 `max_output_tokens` |
| `max_output_tokens` | int | 是 | 模型单次最大输出 Token，网关会注入或收敛请求中的输出上限 |
| `tokenizer` | string | 是 | Tokenizer 标识；当前已实现 `heuristic` |
| `supports_vision` | bool | 否 | 是否支持图片输入；false 时含图片的 tokenize 请求返回能力不足 |
| `supports_tools` | bool | 否 | 工具调用能力元数据 |

## 数据库

ModelGate 启动时只迁移自有的 `api_keys`、`usage_records` 表，**不会创建或修改 Mentorly 的 `users` 表**。

### api_keys

```sql
CREATE TABLE api_keys (
  id BIGINT NOT NULL AUTO_INCREMENT,
  user_id VARCHAR(36) NOT NULL,
  name VARCHAR(100) NOT NULL,
  key_prefix VARCHAR(20) NOT NULL,
  key_hash CHAR(64) NOT NULL,
  status SMALLINT NOT NULL DEFAULT 1,
  expires_at DATETIME NULL,
  created_at DATETIME NOT NULL,
  PRIMARY KEY (id),
  UNIQUE KEY idx_api_keys_key_hash (key_hash),
  KEY idx_api_keys_user_id (user_id),
  KEY idx_api_keys_user_status (user_id, status)
);
```

- `status`：`1` 有效，`0` 已撤销；`expires_at`：`NULL` 表示永久有效。

### usage_records

```sql
CREATE TABLE usage_records (
  id BIGINT NOT NULL AUTO_INCREMENT,
  request_id VARCHAR(64) NOT NULL,
  user_id VARCHAR(36) NOT NULL,
  api_key_id BIGINT NOT NULL,
  model VARCHAR(191) NOT NULL,
  provider VARCHAR(100) NOT NULL,
  input_tokens INT NOT NULL,
  output_tokens INT NOT NULL,
  total_tokens INT NOT NULL,
  usage_source VARCHAR(20) NOT NULL,
  created_at DATETIME NOT NULL,
  PRIMARY KEY (id),
  KEY idx_usage_records_request_id (request_id),
  KEY idx_usage_records_user_id (user_id),
  KEY idx_usage_records_api_key_id (api_key_id),
  KEY idx_usage_records_created_at (created_at)
);
```

`usage_source` 为 `provider`（供应商返回并归一化）或 `estimated`（ModelGate Tokenizer 估算）。记录异步批量写入，不保存 Prompt 或对话正文。

## API 参考

### 通用约定

除 `/v1/tokenize`、`/v1/models/spec` 与 `/v1/chat/completions` 外，网关接口统一返回 `{"code":0,"message":"ok","data":...}`。`/v1` 模型接口认证通过后的错误使用 OpenAI 错误结构：

```json
{"error":{"message":"provider not found","type":"invalid_request_error"}}
```

每个响应包含网关生成的 `X-Request-ID`；未注册路径返回 404；CORS 允许任意来源，方法为 `GET`、`POST`、`DELETE`、`OPTIONS`，允许 `Authorization`、`Content-Type`，暴露 `X-Request-ID`、`Retry-After`。

### GET /health

健康检查，无需认证，返回 `{"code":0,"message":"ok","data":{"status":"ok"}}`。

### 管理接口（Mentorly JWT）

- `POST /api-keys`：请求体 `name`（必填，trim 后 1–100 字符）与 `expires_in`（必填，秒，`0` 永久）；201 返回元数据与仅一次明文 `api_key`。
- `GET /api-keys`：返回当前用户全部 Key 元数据（按 id 倒序）。
- `GET /api-keys/:id`：返回指定 Key 元数据；不存在或非本人返回 404，id 非法返回 400。
- `DELETE /api-keys/:id`：将 Key 置为 `REVOKED`，保留记录且重复删除幂等。

### GET /v1/models/spec

需要 API Key。查询参数 `model` 必填，返回：

```json
{
  "model": "nvidia/nemotron-3.5-super-vl-120b-a12b",
  "context_window": 204800,
  "max_output_tokens": 32768,
  "tokenizer": "heuristic",
  "supports_vision": true,
  "supports_tools": true
}
```

模型未知返回 404，缺少 `model` 返回 400。不消耗限流额度。

### POST /v1/tokenize

需要 API Key。请求：

```json
{
  "model": "nvidia/nemotron-3.5-super-vl-120b-a12b",
  "messages": [
    {"role": "system", "content": "你是一个 AI 助手"},
    {"role": "user", "content": "解释 Go GMP 调度模型"}
  ],
  "tools": []
}
```

响应：

```json
{
  "model": "nvidia/nemotron-3.5-super-vl-120b-a12b",
  "input_tokens": 1250,
  "context_window": 204800,
  "max_output_tokens": 32768,
  "tokenizer": "heuristic",
  "estimated": true,
  "estimation_method": "heuristic",
  "message_tokens": [20, 1230],
  "tool_tokens": 0,
  "media": {"images": 0, "tokens": 0, "exact": false}
}
```

- 支持字符串内容、内容块数组、工具调用消息、工具结果消息与 OpenAI tools 定义。
- 图片输入增加固定 1024 Token 估算并设置 `media.exact=false`；`estimation_method` 追加 `+fixed_media`。
- 模型未知 404，Tokenizer 未实现 422，媒体能力不足 422，请求体非法 400。不消耗限流额度。

### POST /v1/chat/completions

需要用户 API Key。请求体 `model` 必须在 `models.json` 中配置，供应商按模型规格选择。

- **请求改写**：若未提供 `max_tokens`/`max_completion_tokens`，注入模型规格的 `max_output_tokens`；若提供且超过规格上限则收敛到上限。`stream=true` 时自动确保 `stream_options.include_usage=true`。
- **限流**：按用户计数 `ratelimit:user:<user_id>`；超限 429 + `Retry-After`；Redis 不可用 503。
- **转发**：目标地址为供应商 `base_url` + `/chat/completions`，查询参数保留；不转发客户端敏感头与 `X-Provider`。
- **非流式 Usage**：成功 JSON 响应归一化/补充 `usage`；`usage.usage_source` 为 `provider` 或 `estimated`。
- **SSE Usage**：流式响应在 `[DONE]` 前包含标准 usage 分片（供应商提供则归一化带 `usage_source=provider`，缺失则注入 `estimated` 分片）；上游中断时仍按已收到内容估算并写入记录。
- 上游 4xx/5xx 原样透传；上游传输失败返回 OpenAI 格式 502。

## 测试

所有测试文件统一放在顶层 `test/` 目录（按模块拆分，不放在源码目录中），新增测试也请写入该目录。

```bash
gofmt -l .
go vet ./...
go test ./...
go test -race ./...
```

测试覆盖配置/模型规格校验、Token 估算（不同模型、消息结构、工具定义、多模态能力、未知模型、未支持 Tokenizer）、非流式/SSE Usage 解析与估算、Usage 记录与并发写入、JWT 认证、API Key 生命周期、跨用户隔离、用户维度限流、CORS、异常恢复与请求 ID。
