# ModelGate

ModelGate 是 Mentorly 使用的 OpenAI Chat Completions 兼容网关。它统一完成模型目录解析、请求协议适配、输入 Token 预算、上游调用、SSE 原样转发、Usage 归一并持久化、Call ID 幂等和按 API Key 隔离的 Run 聚合。

本版本把职责收敛为两个核心业务模块和一个基础设施层：

- **Model Runtime（`internal/model`）**：`Catalog` 解析模型/供应商，`adapter.go` 按模型的 `request_profile` 适配请求参数，`Gateway` 编排预算检查与调用，`response.go` 负责 SSE 协议观察、输出估算、Usage 结果生成与响应写出策略。
- **Token & Usage（`internal/metering`）**：`token.go` 估算输入输出 Token 与 Input Budget，`normalize.go` 归一化 Provider Usage，`usage.go` 完整拥有 Pending、幂等、重放、租约、最终状态和 Run 聚合。
- **基础设施**：`config`、`database`、`proxy`、`middleware`、`router`、`handler`、`logger`、`service`。HTTP Handler 只处理传输契约，不直接访问 GORM、不构造 UsageRecord、不计算请求指纹。

依赖方向固定为：Handler → Model Runtime → (Metering, ReverseProxy)；Metering 只依赖 Config 与数据库，不依赖 Provider 路由。

```text
HTTP Client
    │
    ▼
Gin Router → Middleware (Lifecycle/CORS/JWT/API Key/Rate Limit/OpenAI errors)
    │
    ▼
Handler
    ├── Model Runtime: Catalog → Tokenizer → Request Adapter → Gateway
    │                         │                    │
    │                         │                    └── Metering.UsageRecorder
    │                         └── httputil.ReverseProxy → Upstream
    └── Metering: Tokenize / Run Usage query
```

## 核心调用链

### 非流式 Chat Completions

1. `middleware.RequestLifecycle` 生成 `X-Request-ID`，`UseOpenAIErrors` 先于 `APIKeyAuth` 注册；`CallHeaders` 校验 `X-Run-ID` / `X-Call-ID`，`RateLimit` 按 `user_id` 计费额度。
2. `handler.ChatCompletions` 在 64 MiB 上限内严格读取一个 JSON 对象，校验 `model` 和布尔 `stream`，通过 `model.ChatRequest` 调用 `Gateway.Chat`。
3. `Gateway.Chat` 调用 `Catalog.Resolve` 得到 ModelSpec、Provider 配置和真实上游模型名；再调用 `TokenEstimator.Tokenize` 完成结构校验、能力校验（tools/vision）和输入预算检查。
4. `AdaptRequest` 按 ModelSpec 的 `request_profile` 转换 `reasoning_effort`、输出上限和 `stream_options`；`model` 字段只替换为 `upstream_model`。
5. `UsageRecorder.BeginCall` 在调用上游前插入 `pending` 行，并在有 `X-Call-ID` 时完成规范化请求指纹与全部幂等状态判定。没有 `Call-ID` 的调用同样先建立 Pending；数据库无法确认状态时返回 503，不调用上游。
6. `httputil.ReverseProxy` 使用服务端 Provider 配置发送请求。网关丢弃客户端认证头，注入服务端 Bearer Key，关闭 POST 自动重放，响应体由 `responseWriter` 观察。
7. 非流式 2xx JSON 在内存中完成 Usage 归一化或估算，`UsageRecorder.CompleteCall` 同步写入 completed 与可选的重放响应，然后写出状态码和最终响应体。无法确认 Usage、传输中断或写库失败的路径写入 `unknown` 或让租约恢复为 `unknown`。

### SSE Chat Completions

1. 只有当请求 `stream=true` 且上游返回 `200 text/event-stream` 时，`responseWriter` 选择 SSE 模式。
2. ReverseProxy 每读到字节，`responseWriter.Write` 先把原始字节写入客户端并立即 flush，再把同一份字节交给独立的 `sseParser`；解析不会阻塞转发。
3. `sseParser` 处理 LF/CRLF/CR、行和事件跨网络分片、多个 `data:` 行、注释/未知字段、`[DONE]`、EOF 前未换行最后一行和末尾 JSON。单行/事件缓冲上限 4 MiB，整体输出估算缓冲上限 8 MiB；超限事件被丢弃并跳到空行后继续解析后续事件，原字节仍全部转发。后续 Provider Usage 仍可被采用，否则终态为 unknown。
4. Provider 的 Usage 只在流正常终结后生效：传输读干净 EOF、没有客户端取消、没有写客户端失败、最后一个事件完整合法。中途中断、客户端断开、非法尾部或不完整 JSON 即使已经看到 usage 字段也写 `unknown`。
5. 没有可靠 Provider Usage 时，只有正常结束的流才按累积输出估算 completed/estimated；流式响应 **绝不插入或改写任何 SSE 数据帧**，调用方通过 Usage 查询接口读取计量结果。
6. 流期间 `pending` 行的租约由后台心跳续期；流结束后 `CompleteCall`/`MarkUnknown` 原子结束状态并停止心跳。

### Tokenize 与 Usage 查询

- `POST /v1/tokenize`：Handler → `Gateway.Tokenize` → `Catalog.Resolve` → `TokenEstimator.Tokenize`。与 Chat 共用同一套输入估算、消息/Tools 数量上限、能力校验和预算公式。
- `GET /v1/usage/runs/:run`：Handler 校验 API Key 身份与 Run ID → `UsageRecorder.ForRun(ctx, apiKeyID, runID)`。
- `POST /v1/usage/query`：Handler 限制 1 MiB 请求体、最多 100 个 Run ID 并去重 → `UsageRecorder.ForRuns` 单次 SQL 聚合并按 `api_key_id` 隔离。

## 环境与启动

- Go 1.26 或更高版本；MySQL（ModelGate 自有数据库）；Redis 6+ 用于用户级限流。
- 在 `model-gate/` 目录启动，网关从当前目录读取 `config.yaml`、`provider.json`、`models.json`：

```bash
cd model-gate
cp config.example.yaml config.yaml
cp provider.example.json provider.json
# 用随机值设置 MODELGATE_JWT_SECRET、MODELGATE_MYSQL_USER、MODELGATE_MYSQL_PASSWORD、
# SPARK_API_KEY、NVIDIA_API_KEY、MODELSCOPE_API_KEY；真实值只放在未跟踪环境/私有配置中。
go run ./cmd/server
```

`/health` 返回进程存活；监听地址来自 `app.server.host/port`。模型配置先参考 `models.json` 与 `models.example.json`。

## 安全与配置

### 私有配置与 Git

以下文件只存在于本地，已被 `.gitignore` 排除，不能提交：

- `config.yaml`（JWT 密钥、MySQL 用户名/密码、运行参数）
- `provider.json`（供应商 API Key）
- `.env*`、`logs/`、本地二进制、临时文件

仓库提供只含占位符的 [config.example.yaml](config.example.yaml) 和 [provider.example.json](provider.example.json)。从 Git 索引移除敏感配置文件不会从历史中删除旧值：曾经被提交或外发的供应商 Key、数据库密码必须到对应控制台轮换，旧密钥泄露不能靠删除文件弥补。

### JWT

- 仅接受 HS256，必须带 `exp` 且未过期，`sub` 非空。
- 密钥 trim 后至少 32 字节；拒绝公开占位词、明显示例/模板值、重复模式和字符种类不足的密钥。
- `app.jwt.secret_key` 可用 `MODELGATE_JWT_SECRET` 覆盖，也可在 YAML 中写 `${MODELGATE_JWT_SECRET}`；占位符未设置或为空会导致启动失败。
- ModelGate 无注册/登录功能，校验密钥必须与 Mentorly 签发方共享同一随机密钥。

### Provider

当前仅配置四个渠道：

| Provider | Base URL（示例） | 认证 |
| --- | --- | --- |
| `spark` | `https://maas-api.cn-huabei-1.xf-yun.com/v2` | `Authorization: Bearer <API Key>` |
| `nvidia` | `https://integrate.api.nvidia.com/v1` | 同上 |
| `modelscope` | `https://api-inference.modelscope.cn/v1` | 同上 |
| `llamacpp` | `http://127.0.0.1:8080/v1` | 可为空；为空时不发送认证头 |

- `api_key` 支持 `${ENV_NAME}` 展开；引用的环境变量缺失/为空会在启动时报出变量名并失败。`spark`、`nvidia`、`modelscope` 的最终 Key 不得为空；只有 `llamacpp` 允许为空。
- Provider 连接的 Base URL、Key 不会通过任何 API 返回；客户端不能传入 `provider`、`upstream_model`、`base_url`、`api_key`、`api_key_id` 覆盖服务端路由（这些字段返回 400）。
- 日志不输出完整 Key；Proxy 重写请求头，只保留 Content-Type、Accept、必要的 Content-Encoding 与服务端认证。

### MySQL / Redis 校验

- MySQL：`host`、`port`、`username`、`password`、`database` 必填；`max_open_conns` 1–1024；`max_idle_conns` 0–`max_open_conns`；`conn_max_lifetime`、`conn_max_idle_time` 为 1–86400 秒。
- Redis：`host`、`port` 必填；`db >= 0`，`pool_size >= 0`。Redis 不可用时限流 fail-closed 返回 503，不调用上游。
- MySQL 用户名/密码和 JWT 支持 `${ENV}` 引用；配置示例使用 `MODELGATE_MYSQL_USER`、`MODELGATE_MYSQL_PASSWORD`、`MODELGATE_JWT_SECRET`。

### 配置示例

`config.example.yaml`：

```yaml
app:
  server:
    host: 127.0.0.1
    port: 9998
  jwt:
    secret_key: "${MODELGATE_JWT_SECRET}"
  api_key:
    user_requests_per_minute: 60
  token:
    safety_ratio: 0.05
  usage:
    write_timeout_seconds: 5
  log:
    level: info
    path: ./logs/app.log
    max_size: 100
    max_backups: 10
    max_age: 30
    compress: true
database:
  mysql:
    username: "${MODELGATE_MYSQL_USER}"
    password: "${MODELGATE_MYSQL_PASSWORD}"
    host: 127.0.0.1
    port: 3306
    database: modelgate
    max_open_conns: 25
    max_idle_conns: 10
    conn_max_lifetime: 300
    conn_max_idle_time: 60
  redis:
    host: 127.0.0.1
    port: 6379
    db: 0
    pool_size: 0
```

`provider.example.json`：

```json
{
  "spark": {
    "base_url": "https://maas-api.cn-huabei-1.xf-yun.com/v2",
    "api_key": "${SPARK_API_KEY}"
  },
  "nvidia": {
    "base_url": "https://integrate.api.nvidia.com/v1",
    "api_key": "${NVIDIA_API_KEY}"
  },
  "modelscope": {
    "base_url": "https://api-inference.modelscope.cn/v1",
    "api_key": "${MODELSCOPE_API_KEY}"
  },
  "llamacpp": {
    "base_url": "http://127.0.0.1:8080/v1",
    "api_key": ""
  }
}
```

### models.json

每个顶层键是公开模型 ID。Provider 是调用渠道（只来自 `provider.json`），Model 是目录项，RequestProfile 决定协议参数，Thinking/Capability 是模型规格。不得根据模型名字符串猜测协议或能力。

```json
{
  "nvidia/nemotron-3.5-super-vl-120b-a12b": {
    "provider": "nvidia",
    "upstream_model": "nvidia/nemotron-3.5-super-vl-120b-a12b",
    "context_window": 204800,
    "max_output_tokens": 32768,
    "tokenizer": "heuristic",
    "supports_vision": true,
    "supports_tools": true,
    "request_profile": "nemotron",
    "thinking": {
      "supported": true,
      "default_effort": "high",
      "supported_efforts": ["none", "low", "medium", "high"],
      "allow_disable": true
    }
  }
}
```

- `request_profile` 只接受 `openai`（默认）、`nemotron`、`minimax`、`modelscope_qwen`、`llamacpp_qwen`；协议转换全部在 `adapter.go`，由模型配置决定。
- `supports_tools=false` 时带 tools/tool_choice/functions/function_call 的请求返回 400；空的 `tools: []` 不受影响。`supports_vision=false` 时任何图片块返回 400，未知媒体/输入 audio/video 也返回明确错误，不会静默忽略。
- `thinking.supported=false` 时不能带思考字段；支持时 `supported_efforts` 必填，`default_effort` 必须在其中；`allow_disable` 与包含 `none` 的声明必须一致；`budget=true` 只允许用于 `modelscope_qwen`。`reasoning_effort` 是唯一对外思考参数。
- `tokenizer` 当前只支持 `heuristic`；`context_window > max_output_tokens` 且启动时 `input_budget > 0`。当前仓库的模型清单见 [models.json](models.json)，通用示例见 [models.example.json](models.example.json)。

## Token 与 Usage 语义

### 输入 Token 与 Input Budget

公式保持不变：

```go
inputBudget := int(float64(contextWindow) * (1 - safetyRatio)) - maxOutputTokens
```

预算检查发生在调用上游前。估算覆盖：

- `messages`：role/name、字符串或文本块、tool_calls、tool_call_id、reasoning/function/refusal 等字段；
- 图片：每个固定 1024 Token，`media.exact=false`，`estimation_method` 追加 `+fixed_media`，不冒充精确 Tokenizer；
- `tools`、`functions`、`tool_choice`、`response_format`（含 JSON Schema）和 `function_call`；
- 其他未知顶层字段保守按 compact JSON 计数，不静默忽略可能占用上下文的扩展内容。

`breakdown` 仍为固定六桶：`system`、`tools`、`summary`、`user`、`assistant`、`tool_results`，总和等于 `input_tokens`。由于没有单独的 schema 桶，`tools` 桶（以及 `tool_tokens`）包含 tools 定义、tool_choice、response_format/functions 和保守计入的额外字段。`category: "summary"` 是唯一合法消息 category，只影响归类不改变总量。

上限：

- `/v1/chat/completions` 与 `/v1/tokenize` 请求体各 64 MiB；
- 最多 4096 条 messages；tools + functions 最多 128 个；单条 message 最大 8 MiB；
- 超过预算返回 400，且不创建 Pending、不调用上游。

### Usage 归一化

- 输入/输出优先标准 `prompt_tokens`/`completion_tokens`，缺失时兼容 `input_tokens`/`output_tokens`；两端都必须合法才接受为 Provider Usage，非法数值、负数、布尔、浮点或字符串视为无效。
- `total_tokens` 总是归一化为输入 + 输出，不信任不一致的 provider total。
- `cached_tokens` 依次取标准 `prompt_tokens_details.cached_tokens`（合法 0 优先且不回退）、`input_tokens_details.cached_tokens`、`prompt_cache_hit_tokens`、`cache_read_input_tokens`、`cache_read`；只取第一个合法值，不相加，最终截断到 `prompt_tokens`。
- `reasoning_tokens` 只来自供应商明确字段（`completion_tokens_details.reasoning_tokens`、`output_tokens_details.reasoning_tokens` 或顶层 `reasoning_tokens`），截断到 `completion_tokens`，不从思考文本推算；估算 Usage 的该值为 0。
- `usage_source` 为 `provider` 或 `estimated`；只有供应商返回合法 Usage 时才会是 provider。
- 非流式成功响应会写回归一化（或估算并补充）的 `usage` 字段；SSE 数据帧原样透传，不插入/改写 usage 帧。Mentorly 通过 Usage 查询接口获取计量，不需要修改现有请求字段。

### Pending、Completed、Unknown

- `pending`：上游调用进行中；所有 Chat 调用在调用上游前都会登记 pending（即使没有 `X-Call-ID`）。无法写入/确认 pending 时返回 503，绝不调用上游。
- `completed`：正常终结且有 Provider Usage 或可靠估算。Token 结果保存为不可变终态。
- `unknown`：调用终结但无法确认 Usage（非 2xx、传输失败、客户端取消、超限解析、非法尾部、写库失败后恢复等）。unknown 的 Token 列清零但不等同于零消耗：Run 聚合单独统计 `unknown_calls`，不将其 Token 计入 completed 总和，`complete=false`。
- Pending 使用 `lease_expires_at`（默认 30 秒）和每三分之一租期一次心跳。回收程序只处理 `status=pending AND lease_expires_at IS NOT NULL AND lease_expires_at <= now` 的行，不按 `created_at` 猜死活动调用；活跃长 SSE 会续租。旧版本无租约的 pending 行先被安全授予租约，不立即按创建时间死亡。多实例下条件 UPDATE 防止重复状态转换。心跳连续失败到租约失效时取消派生上游请求上下文，避免“已被回收却仍继续生成”。
- 最终写库失败不会丢模型响应；网关会再尝试标记 unknown，若写库持续不可用，行保持 pending 并由后台恢复在租约过期后收敛；恢复绝不覆盖已 completed 的行。

### Call ID 幂等与响应重放

唯一范围仍为 `(api_key_id, call_id)`；不同 API Key 的相同 Call ID 独立。仅当请求带合法 `X-Call-ID` 时启用幂等，请求指纹是 Metering 对 canonical JSON（键排序、保留数字字面量、拒绝尾随数据）计算的 SHA-256。

| 已有状态 / 条件 | 处理 |
| --- | --- |
| `pending` 且租约未过期 | 409，不调用上游 |
| `pending` 且租约过期 | 先条件更新为 `unknown`，409，不调用上游 |
| `completed`、指纹相同、非流式且 `replayable=true` | 返回保存的 HTTP Status / 安全响应头 / 正文，不调用上游、不新增 Usage |
| `completed` 但曾流式、正文超过上限或标记不可重放 | 409 明确错误，不调用上游 |
| `unknown` | 409，不调用上游 |
| 指纹不同 | 409，不调用上游 |
| 唯一冲突后读不到记录 / 查询失败 | 503，不调用上游 |
| 其他数据库写入、连接或事务失败 | 非冲突错误 → Handler 返回 503，不调用上游 |

- 插入 Pending 失败时不会尝试猜测重复；只有唯一约束冲突才进入状态重读。`BeginCall` 返回给 Gateway 的只有承诺的 `Call` 句柄、`Replay` 指令或错误，Gateway 不查询数据库、不构造 `UsageRecord`、不计算指纹。
- 重放正文只在存在有效 `X-Call-ID`、非流式、2xx JSON 且长度不超过 `UsageRecorder.MaxReplayBody`（默认 1 MiB）时保存。超限仍正常完成并持久化 Usage，但记录显式 `replayable=false`、不保存正文；同 Call ID 再次请求返回 409，不会重新调用模型。无 Call ID 不保存正文。
- 重放保留 HTTP Status、Content-Type、Cache-Control/Content-Disposition/ETag/Last-Modified 等安全头；不保存/重放客户端/上游的 X-Request-ID、CORS、日期或 hop-by-hop 头。每次 HTTP 请求仍生成新的 `X-Request-ID`。
- 流式响应不保存完整 SSE；completed 后重放返回 409。上游 4xx/5xx 或传输失败不保存可重放正文，终态为 unknown。

### SSE 细节

- 正常终结定义：上游 Body 干净读到 EOF（或读到 `[DONE]` 后干净 EOF）、没有读/写错误、没有客户端/租约取消、且最后事件合法完整。
- `[DONE]` 之后的额外字节仍原样转发但不参与解析；最大单行/事件 4 MiB，输出估算累计 8 MiB。超限不中断转发，只丢弃当前事件并跳至空行后继续解析；后续可靠 Provider Usage 仍可采用，缺少可靠 Usage 时终态为 unknown。
- 多个 `data:` 行按 SSE 规范以换行拼接；注释行和未知字段转发但忽略；非法 JSON 不中断转发，但污染输出估算；若已读到可靠 Provider Usage 且流正常终结仍可按 provider 完成，流尾非法/不完整则 unknown。
- 流式/非流式共用 `NormalizeProviderUsage` 和同一输出估算器。工具调用按 `index` 合并 `id`/`type`/`function.name`，`function.arguments` 增量拼接，最终只对规范化后的工具调用结构计费一次，不重复计算每个分片的 `index`/`id` 等结构字段。

### Run 聚合

`RunUsage` 字段：

- `model_calls = completed + unknown`，`pending_calls`、`unknown_calls` 单独暴露；
- `input_tokens`、`output_tokens`、`total_tokens` 只汇总 `completed` 行，没有 completed 时为 `null`；
- `cached_tokens`、`reasoning_tokens` 只汇总 completed；
- `complete = 有记录且 pending_calls == 0 且 unknown_calls == 0`；
- `usage_source` 只按 completed 行：全部 provider → `provider`，全部 estimated → `estimated`，混合 → `mixed`，无 completed → `unknown`。

## MySQL 与迁移

ModelGate 只在自有数据库中迁移 `api_keys` 与 `usage_records`。`database.Migrate` 使用 GORM `AutoMigrate`：

- 它会创建缺失表和索引、添加缺失列，并可能按 Go 模型调整列类型/长度；**不会**删除已废弃的列/表，也不会重命名。
- 因此不能把 AutoMigrate 当成不会修改表的建表工具。旧版本 `usage_records` 升级时，本版本会新增 `reasoning_tokens`、`response_headers`、`replayable`、`lease_expires_at`、`updated_at` 及租约索引；随后只回填 NULL 的字符串/时间字段，不触碰 Token、状态或正文，保留已有行。
- 旧 completed 行没有 `replayable=true` 标记，按“completed 但不可重放”处理，不会重新调用上游；这避免把旧行误当可重放，也不破坏历史 Token。需要删除字段/表时必须另外编写经人工审核的迁移，不能依赖 AutoMigrate 丢弃数据。
- `api_keys` 保存用户标识、Key 前缀与 SHA-256 摘要；`usage_records` 的 `(api_key_id, call_id)` 唯一约束是数据层去重的一部分，`(api_key_id, run_id)` 用于聚合；不建立指向外部系统/用户表的外键（API Key 撤销保留记录，Usage 必须保留）。
- 生产变更前请先在数据库备份上验证；不要为了升级直接清空磁盘上的模型数据库。

## HTTP 服务与生命周期

- `main` 只调用 `run` 并输出最终启动/退出错误；`run` 负责加载配置、初始化 Logger/MySQL/Redis/认证/目录/计量/运行时/路由，并在所有返回路径通过 defer 释放资源。
- HTTP 使用标准库 `http.Server`：`ReadHeaderTimeout=10s`、`IdleTimeout=2m`、`MaxHeaderBytes=1 MiB`，不设置固定 `WriteTimeout`（长 SSE 不能被短写超时截断）。
- 监听 `SIGINT`/`SIGTERM` 后调用 `Shutdown`，默认最多等待 60 秒让进行中的请求（包括 SSE）结束；超时调用 `Close` 并记录错误。随后停止租约恢复 goroutine、关闭 Provider 空闲连接、Redis 与 MySQL、同步 Logger。
- 上游使用共享有界 `http.Transport`：Dial 超时 10 秒、ResponseHeaderTimeout 5 分钟、空闲连接 90 秒、每主机 16 个空闲连接；请求取消由请求 Context 传播，不设固定总超时以免截断合法长流。

## API 参考

### 通用约定

- 管理接口与健康检查：成功 `{"code":0,"message":"ok","data":...}`；错误 `{"code":HTTP状态码,"message":"..."}`。
- `/v1/*` 经 API Key 认证后的成功使用正常 JSON；所有错误（包括认证失败、模型不存在、参数错误、限流、幂等冲突、上游失败）均使用 OpenAI 错误体 `{"error":{"message":"...","type":"..."}}`。`/v1` 下未知路径 404 和错误方法 405 也使用 OpenAI 格式；其他路径保持管理信封。
- 每个响应带网关生成的新 `X-Request-ID`；客户端提供的合法 `X-Run-ID`、`X-Call-ID` 在成功/错误响应头回显；非法格式 400 且不回显、不消耗限流额度。
- 上游 4xx/5xx 状态码与响应体原样透传；上游传输错误返回 OpenAI 格式 502。写库失败不会把已完成的模型响应替换成 500；Authentication/限流等失败不转发上游。

### 管理接口（JWT）

- `POST /api-keys`：JSON `name`（trim 后 1–100 字符）、`expires_in`（秒，0 永久）；201 返回元数据与仅此一次明文 `api_key`。
- `GET /api-keys`：当前 JWT 用户的 Key 元数据列表（id 倒序）。
- `GET /api-keys/:id`、`DELETE /api-keys/:id`：只操作本人 Key；不存在/非本人 404，id 非法 400；DELETE 为撤销并保留记录（幂等）。

### GET /health

无需认证：`{"code":0,"message":"ok","data":{"status":"ok"}}`。

### GET /v1/models

需要 API Key。返回当前可实际使用的模型目录（已通过 Tokenizer 与 Input Budget 校验），按 `provider`、`model` 稳定排序；不包含 Provider 的 BaseURL、API Key 或连接配置，不消耗模型限流额度。

```json
{
  "models": [
    {
      "model": "nvidia/nemotron-3.5-super-vl-120b-a12b",
      "provider": "nvidia",
      "context_window": 204800,
      "max_output_tokens": 32768,
      "input_budget": 161792,
      "supports_vision": true,
      "supports_tools": true,
      "supports_thinking": true
    }
  ]
}
```

`provider` 是模型所属供应商（如 `spark`、`nvidia`、`modelscope`、`llamacpp`），供前端展示和随机切换；模型选择由 Mentorly 的 `GET /api/v1/models` / `POST /api/v1/models/select` 暴露给前端，选择后影响后续运行。未知模型、缺少 API Key 等错误沿用 `/v1` OpenAI 错误体。

### GET /v1/models/spec?model=...

需要 API Key。返回 `model`、`context_window`、`max_output_tokens`、`input_budget`、`tokenizer`、`supports_vision`、`supports_tools`、`request_profile`、`thinking`。未知模型 404，缺少 model 400；不消耗模型限流。

### POST /v1/tokenize

需要 API Key，请求体最多 64 MiB，拒绝非法/尾随 JSON。支持 `model`、`messages`、`tools`、`tool_choice`、`response_format`、`functions`、`function_call`，并对未知顶层字段保守计数。响应字段与之前一致：

```json
{
  "model": "nvidia/nemotron-3.5-super-vl-120b-a12b",
  "input_tokens": 1250,
  "context_window": 204800,
  "max_output_tokens": 32768,
  "input_budget": 161792,
  "tokenizer": "heuristic",
  "estimated": true,
  "estimation_method": "heuristic",
  "message_tokens": [20, 1230],
  "tool_tokens": 0,
  "media": {"images": 0, "tokens": 0, "exact": false},
  "breakdown": {"system": 20, "tools": 0, "summary": 0, "user": 1230, "assistant": 0, "tool_results": 0}
}
```

未知模型 404，非法请求/超限 400，Tokenizer 未配置 422，不支持媒体或 tools 能力 422。估算始终标记 `estimated=true` 及方法；`media.exact=false` 表示固定近似值。

### POST /v1/chat/completions

需要 API Key；请求体最多 64 MiB。

- `model` 必填且必须精确命中目录；真实上游模型名和 Provider 由目录决定。
- `stream` 必须为 JSON 布尔；`reasoning_effort` 是唯一思考参数；`max_tokens`/`max_completion_tokens` 超模型上限或非正整数 400。
- 能力校验（tools/vision/媒体）和输入预算发生在调用上游前；错误 400/404 等均不产生 Pending。
- 保留 `POST /v1/chat/completions` 为唯一模型入口；调用方不能指定上游 BaseURL、Key 或 Provider。
- 非流式 2xx JSON 归一化/估算 `usage` 后写出；`usage` 包含 `prompt_tokens`、`completion_tokens`、`total_tokens`、`cached_tokens`（在 `prompt_tokens_details`）、`reasoning_tokens`、`usage_source`。缺 usage 时估算并补充 `usage_source=estimated`。
- SSE 2xx 响应**逐字节原样实时转发**，不注入/改写任何数据帧；成功/失败后通过 Usage API 查看计量。SSE 的 `pending` 在流终结前保持，正常结束后写 completed（provider 或 estimated），中断/取消/非法尾部（以及无可靠 Provider Usage 的解析超限）写 unknown。
- `X-Call-ID` 规则见“Call ID 幂等与响应重放”。成功与错误响应头均回显合法调用关联头。
- 无 Call ID 的调用不做去重，但仍登记/完成 Usage。所有 Chat 调用都要求可写入 Pending；数据库不可确认时 503，不调用上游。

### GET /v1/usage/runs/:run

需要 API Key。Run ID 必须匹配 `^[A-Za-z0-9_-]{1,64}$`；按当前 API Key 隔离返回 RunUsage。缺失 Run 返回零值结构（`usage_source=unknown`，Token 为 null）。不消耗模型限流。

### POST /v1/usage/query

需要 API Key，请求体最多 1 MiB，严格 JSON，拒绝尾随数据。请求 `{"run_ids":[...]}`：去重前非空且最多 100 项，每项匹配同一 Run ID 正则；响应 `{"runs":{...}}` 只包含当前 API Key 有记录的 Run。错误使用 OpenAI 格式（413/400/401）。

## 测试

```bash
cd model-gate
go test ./...
go test -race ./...
go vet ./...
go build ./...
```

测试位于 `test/`（HTTP 服务生命周期测试在 `cmd/server/main_test.go`）。覆盖配置/密钥/JWT、MySQL 校验与迁移升级、Token 预算与能力、Usage 归一化（cached/reasoning）、Provider 与估算 Usage、Pending/Completed/Unknown、租约续期与恢复、数据库失败/查询失败不转发、Call ID 并发/隔离/重放上限/安全响应头、SSE 分片/CRLF/多行 data/EOF 无换行/`[DONE]`/大 Tool Call/非法 JSON/截断/客户端取消/内存上限、错误中间件顺序、404/405、请求体限制、API Key 生命周期、限流、CORS、请求 ID、恢复与优雅关闭。

供应商调用均使用 `httptest`/真实本地 TCP mock 验证，不携带或使用真实供应商密钥；真实供应商联调需在轮换泄露密钥后单独进行。
