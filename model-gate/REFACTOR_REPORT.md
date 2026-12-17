# ModelGate 重构交付报告

日期：2026-12-17。范围：`model-gate/` 的实际 Git 工作区。工作区的其他未提交修改未被回退或覆盖。

## 1. 最终架构

```text
HTTP Client
    │
    ▼
Gin Router ── Middleware：RequestLifecycle / CORS / JWT / API Key / CallHeaders / RateLimit / OpenAI Errors
    │
    ▼
HTTP Handler（只做 HTTP 解析与错误映射）
    ├── Model Runtime: Catalog → TokenEstimator → Request Adapter → Gateway
    │                    │                                  │
    │                    │                                  └── Metering UsageRecorder
    │                    └── httputil.ReverseProxy → Provider HTTP Transport
    └── Metering: Tokenize / RunUsage / ForRuns
```

- **Model Runtime (`internal/model`)**：模型/供应商解析、能力与预算前置校验、请求协议适配（含 Thinking）、JSON/SSE 上游调用、SSE 协议观察、输出估算、响应策略。
- **Token & Usage (`internal/metering`)**：Token 估算与 Input Budget、Usage 归一化、reasoning/cached 统计、Pending/Completed/Unknown 状态机、请求指纹、Call ID 幂等、重放决策与存储、租约续期/恢复、Run 聚合。
- **基础设施**：配置、MySQL、Redis、Provider ReverseProxy、JWT/API Key 认证、限流、日志、Router、Handler。
- 边界：Handler 不访问 GORM；Catalog 不接触 Usage；Proxy 不计算 Token 或管理 Usage；Model/Metering 不依赖 Gin；Metering 不依赖 Provider 路由。依赖无环。

## 2. 核心调用链

### 非流式模型调用

`handler.ChatCompletions` → 有界 JSON 解析 / 身份与关联头 → `model.Gateway.Chat` → `Catalog.Resolve` → `TokenEstimator.Tokenize`（结构、能力、预算）→ `AdaptRequest`（RequestProfile / Thinking / 输出上限）→ `UsageRecorder.BeginCall`（Pending、指纹、幂等、`Call` 句柄）→ `httputil.ReverseProxy` → `responseWriter` 观察 JSON / Usage → `UsageRecorder.CompleteCall`（Status、Usage、受限重放）→ 写出最终响应体。

上游调用之前的关键失败路径：模型/参数/预算无效 → 4xx；`BeginCall` 返回已确认冲突 → 409；唯一冲突无法读取或数据库不可确认 → 503。三者都不调用上游，不留下 Pending。

### SSE 模型调用

`handler.ChatCompletions` → `Gateway.Chat` → `BeginCall` → `ReverseProxy` → `responseWriter.Write` 先把每次读到的字节原样写入客户端并 flush → 同一份字节交给独立 `sseParser.consume`。解析器处理分片、LF/CRLF、多行 `data:`、注释、`[DONE]`、EOF 最后一行、工具调用增量与大小上限，不写回也不延迟数据帧。`ServeHTTP` 返回后 `finishSSE`：只有上游读干净 EOF、无取消/写错、最后事件合法完整时才 `CompleteCall`（Provider Usage 优先，否则 Output Estimate）；否则 `MarkUnknown`。

### Tokenize / Usage / API Key

- `POST /v1/tokenize`：Handler → `Gateway.Tokenize` → `Catalog.Resolve` → `TokenEstimator.Tokenize`，与 Chat 共用估算器与上限。
- `GET /v1/usage/runs/:run`：Handler 校验身份和 Run ID → `UsageRecorder.ForRun`。
- `POST /v1/usage/query`：Handler 校验 1 MiB 上限/100 个 ID/身份隔离 → `UsageRecorder.ForRuns`。
- API Key 管理：`handler.APIKeyHandler` → `service.APIKeyService` → `api_keys`；JWT 管理认证为无状态 HS256 验签，不查询用户表。
- 后台 Pending 恢复：`main.run` 启动 `UsageRecorder.RunRecovery`；每次 `RecoverExpiredCalls` 只处理已确认过期租约；心跳续租/失败取消由 `Call` 管理。

## 3. 关键修复与语义

### 安全

- `provider.json` 与含 DB/JWT 凭据的 `config.yaml` 从 Git 索引移除（本地实际文件保留、权限 600），加入 `.gitignore`；新增 `config.example.yaml`、`provider.example.json` 仅含占位符。
- Provider `api_key`、MySQL username/password、JWT 支持 `${ENV}` 展开；缺失必需变量启动失败，错误只输出变量名。除 `llamacpp` 外必需 Provider Key。
- JWT：拒绝短密钥、公开占位词/模板值、单一字符、低字符种类和重复模式；保留 HS256、必需 `exp`、非空 `sub`。
- 日志与错误不输出 Provider Key；Provider 配置不通过 API 暴露；客户端无法以 `provider`/`base_url`/`api_key` 等字段覆盖路由。

### Usage 与幂等

- Gateway 不再构造 `UsageRecord`、生成指纹或查询数据库；Metering 提供 `BeginCall`、`CompleteCall`、`MarkUnknown`、`RecoverExpiredCalls`、`RunRecovery`、`ForRun`、`ForRuns`。
- `(api_key_id, call_id)` 唯一约束；唯一冲突才重读，非唯一 DB 错误直接 503；查询失败/无记录/状态不可确认均不调用上游。
- 状态：completed 可重放 → 返回保存的状态/头/体；completed 不可重放、streaming、pending、unknown、指纹冲突 → 409；过期 pending 先条件转 unknown 再冲突。
- 非流式重放正文仅在有 Call-ID、2xx JSON、非流式且 ≤1 MiB 时存储；超限仍正常计算完成 Usage，但标记不可重放，不存正文；重放不调用上游。重放只恢复安全响应头，不恢复请求 ID/CORS/日期头。
- Pending 使用 30s 租约与约每 10s 续期；只有 `lease_expires_at <= now` 的 pending 可恢复；旧无租约 pending 先被授予租约；恢复不按 `created_at` 动态猜活跃请求；多实例用条件 UPDATE。
- 心跳续租失败到租约失效时取消派生上游请求 Context，防止已回收调用继续生成。

### Token / Usage

- 输入预算公式不变；覆盖 messages、tools/functions、tool_choice、response_format/JSON Schema 及未知顶层字段；图片固定估算且标记 `media.exact=false`；超出预算在调用前 400。
- `supports_tools=false` 时 tools/tool_choice/functions 相关请求 400；`supports_vision=false` 时图片 400；未知内容/媒体块明确拒绝，不静默丢弃。
- Provider Usage 优先；缺失或非法时估算，估算不冒充 provider；`cached_tokens` 优先级与截断保留；新增 `reasoning_tokens`（Provider 明确字段才取值，估算为 0），同步 DB、Run 聚合（累加 completed）与 API 响应。
- SSE 工具调用按 index 合并 id/type/name，arguments 增量拼接；最终只计一次规范化结构。单行/事件 4 MiB、输出估算 8 MiB 有界；超限事件丢弃并跳到空行后继续解析后续事件，原字节仍转发；后续 Provider Usage 可完成，否则 unknown。
- SSE 帧原样转发、不注入 estimated usage 帧；非流式 JSON 仍归一化/补充 usage，便于现有调用方读取。

### HTTP / DB / 生命周期

- `/v1` 的 API Key 认证错误、模型/参数/上游/限流/幂等错误及 404/405 统一 OpenAI 错误体；管理接口仍为 `{code,message,data}` 信封；中间件顺序修复为 `UseOpenAIErrors` 在认证之前。
- Chat/Tokenize/Usage Query/API Key Create 使用共享有界 JSON 解码器：拒绝非法/尾随 JSON；Chat/Tokenize 64 MiB，Usage Query 1 MiB，API Key Create 64 KiB。
- MySQL 配置校验补齐 host/port/username/password/database/连接池边界；GORM `TranslateError` 用于唯一约束识别；迁移新增 `reasoning_tokens`、`response_headers`、`replayable`、`lease_expires_at`、`updated_at` 和租约索引，并安全回填旧 NULL 字符串/时间；不删除旧列/旧数据。
- `main.run` 统一初始化/清理：Logger Sync、MySQL Close、Redis Close、Transport IdleConnections、恢复 goroutine 停止；标准库 `http.Server` 配置 ReadHeaderTimeout/IdleTimeout/MaxHeaderBytes，捕获 SIGINT/SIGTERM，Shutdown 等待活动请求（含 SSE）60s 后强制 Close，不设置截断长流的 WriteTimeout。
- Provider Transport 共享有界连接池：Dial 10s、ResponseHeaderTimeout 5m、空闲连接 90s/每主机 16；客户端取消沿用请求 Context。

## 4. 文件变更清单

相对 `model-gate/`，相对 Git `HEAD`：31 个修改、31 个新增、11 个从跟踪树删除（其中 2 个是本地私有配置转移为未跟踪，另有 8 个旧源文件和 1 个旧测试文件删除）。

（本报告文件 `REFACTOR_REPORT.md` 是交付文档，不计入上述源码/测试统计。）

### 4.1 从 Git 索引移除，本地保留

| 文件 | 操作 | 原因 |
| --- | --- | --- |
| `config.yaml` | 从 Git 索引移除、本地保留 | 含 DB/JWT 凭据；加入 ignore，提供 example |
| `provider.json` | 从 Git 索引移除、本地保留 | 含真实 Provider 密钥；加入 ignore，提供 example |

### 4.2 删除/合并旧实现

| 文件 | 操作 | 原因 |
| --- | --- | --- |
| `internal/database/migrate.go` | 删除 / 合并 | `Migrate` 移入 `mysql.go`；无独立职责 |
| `internal/handler/relay.go` | 删除 | 旧单体转发 Handler，被 `handler/chat.go`、`model/*`、`metering/*` 的显式职责取代 |
| `internal/middleware/logger.go` | 删除 / 合并 | 请求日志并入 `lifecycle.go` |
| `internal/middleware/recovery.go` | 删除 / 合并 | panic 恢复并入 `lifecycle.go` |
| `internal/response/openai.go` | 删除 / 合并 | OpenAI 错误体统一到 `apierror/body.go`，供 response 与 proxy 共用 |
| `internal/service/usage.go` | 删除 | Usage 查询/聚合移入 `metering/usage.go` |
| `internal/token/service.go` | 删除 | 旧 Token 服务整体替换为 `metering` 估算器 |
| `internal/token/tokenizer.go` | 删除 | 旧 Tokenizer 与类型合并进 `metering/token.go` |
| `test/token/token_test.go` | 删除 | 旧实现测试由 `test/metering/token_test.go` 取代 |

> 过程说明：本轮曾新增 `internal/metering/tokenizer.go` 作为估算器类型文件，最后合并进 `internal/metering/token.go`，最终树不再有该文件。`internal/handler/relay.go` 等旧实现未保留兼容双轨。

### 4.3 新增文件

| 文件 | 操作 | 原因 |
| --- | --- | --- |
| `config.example.yaml` | 新增 | 全量配置示例，敏感值用环境变量占位 |
| `internal/apierror/body.go` | 新增 | 共享 OpenAI 错误体 |
| `internal/config/json.go` | 新增 | 配置 JSON 严格解码（拒绝未知字段/尾随数据） |
| `internal/handler/chat.go` | 新增 | Chat HTTP 边界（解析、头、Gateway 调用、错误映射） |
| `internal/handler/request.go` | 新增 | 共享有界 JSON 请求体解析/错误映射 |
| `internal/handler/usage.go` | 新增 | Run Usage 查询 Handler 与输入约束 |
| `internal/metering/normalize.go` | 新增 | Provider Usage 归一化、cached/reasoning、estimated fields |
| `internal/metering/token.go` | 新增（含合并） | Token 估算、预算、能力校验、协议无关输入计数 |
| `internal/metering/usage.go` | 新增 | UsageRecorder 完整生命周期、幂等、租约、恢复、聚合 |
| `internal/middleware/callid.go` | 新增 | X-Run-ID/X-Call-ID 校验与回显 |
| `internal/middleware/lifecycle.go` | 新增（含合并） | 请求 ID、访问日志、panic 恢复 |
| `internal/model/adapter.go` | 新增 | RequestProfile/Thinking/输出上限适配 |
| `internal/model/catalog.go` | 新增 | 模型与 Provider 解析 |
| `internal/model/gateway.go` | 新增 | Model Runtime 业务编排与 Metering 调用 |
| `internal/model/response.go` | 新增 | JSON 响应、SSE 协议解析/转发观察、输出估算/Usage 结果 |
| `test/metering/token_test.go` | 新增 | Token 估算/预算/能力/限额/breakdown 测试 |
| `test/metering/normalize_test.go` | 新增 | Usage 归一化、cached/reasoning/估算来源测试 |
| `test/metering/usage_test.go` | 新增 | 幂等生命周期、重放上限、DB 故障、租约恢复测试 |
| `test/model/adapter_test.go` | 新增 | RequestProfile / Thinking 适配测试 |
| `test/model/catalog_test.go` | 新增 | Catalog 解析/错误校验测试 |
| `test/model/gateway_test.go` | 新增 | 四 Provider 路由、上游模型/认证/路径测试 |
| `test/router/cached_usage_test.go` | 新增 | 流式/非流式 cached 归一化测试 |
| `test/router/chat_runtime_test.go` | 新增 | 预算与 Thinking 端到端测试 |
| `test/router/idempotency_test.go` | 新增 | Call ID 状态机、并发、跨 Key 测试 |
| `test/router/refactor_regression_test.go` | 新增 | 能力/路由覆盖、重放上限/头、DB 状态失败、404/405、体限制测试 |
| `test/router/relay_request_test.go` | 新增 | 转发模型名/stream 类型校验测试 |
| `test/router/sse_protocol_test.go` | 新增 | SSE 分片/CRLF/多行/EOF/截断/Tool Call/内存上限测试 |
| `test/router/usage_helpers_test.go` | 新增 | Usage 测试共享断言/指纹/插入帮助函数 |
| `test/router/usage_lifecycle_test.go` | 新增 | 未知终态、SSE 终结、客户端取消、写库失败测试 |
| `test/router/usage_query_test.go` | 新增 | Run 聚合/批量查询/隔离测试 |
| `cmd/server/main_test.go` | 新增 | HTTP Server 超时配置与优雅关闭排空测试 |

### 4.4 修改文件

| 文件 | 操作 | 原因 |
| --- | --- | --- |
| `.gitignore` | 修改 | 忽略本地 config/provider、日志、二进制、临时/环境变量文件 |
| `README.md` | 重写 | 与新架构/安全/幂等/SSE/迁移/API 契约一致 |
| `cmd/server/main.go` | 重构 | `run` 生命周期、资源清理、租约恢复启动、优雅关闭、无 WriteTimeout |
| `internal/config/config.go` | 重构 | 环境变量展开、JWT 随机性校验、MySQL 完整校验 |
| `internal/config/models.go` | 修改 | Thinking 字段一致性与 budget 适用 profile 校验 |
| `internal/config/providers.go` | 修改 | Provider Key 环境变量展开、必需 Key 规则、URL 去空白 |
| `internal/database/model.go` | 修改 | 新增 reasoning/headers/replayable/lease/updated 字段与索引 |
| `internal/database/mysql.go` | 重构 | Driver config、TranslateError、连接池参数、合并 Migrate/安全回填 |
| `internal/handler/apikey.go` | 修改 | 使用共享有界严格 JSON 解码器 |
| `internal/handler/token.go` | 重构 | Tokenize 请求体限制/尾随拒绝/能力错误/新估算器入口 |
| `internal/logger/logger.go` | 修改 | Logger 不再导入 Gin；Gin 适配由 main 组装 |
| `internal/middleware/cors.go` | 修改 | 放行/暴露 X-Run-ID、X-Call-ID |
| `internal/middleware/identity.go` | 精简 | 移除 provider context setter；身份读取职责保留 |
| `internal/middleware/jwt.go` | 修改 | 无状态 HS256 验签，不查询用户表 |
| `internal/proxy/proxy.go` | 重构 | 共享有界 Transport、BodyObserver、安全响应头、CloseIdleConnections |
| `internal/response/response.go` | 修改 | 共享 OpenAI 错误格式开关与 NoRoute/NoMethod 支持 |
| `internal/router/router.go` | 修改 | 中间件顺序修复、404/405 OpenAI 格式、路由组装 |
| `internal/service/apikey.go` | 修改 | 只依赖自有 `api_keys`，移除对外部用户表查询 |
| `internal/service/auth.go` | 重构 | 无状态 JWT 验签与安全 Secret 校验复用 |
| `models.json` | 修改 | 同步模型 profile/Thinking 能力声明 |
| `models.example.json` | 修改 | 补充合法 thinking 配置示例 |
| `provider.example.json` | 修改 | 四个 Provider 示例改为环境变量占位符，llama 可空 |
| `test/config/config_test.go` | 修改 | 覆盖环境变量、JWT 模板拒绝、MySQL 校验与示例可加载 |
| `test/config/models_test.go` | 修改 | Provider 必需 Key/环境变量与 thinking budget 校验 |
| `test/database/migrate_test.go` | 修改 | 新列/租约索引与旧表无损升级测试 |
| `test/logger/logger_test.go` | 修改 | 适配 Logger 不再接管 Gin |
| `test/router/ratelimit_test.go` | 修改 | 适配无用户表与新的 Gateway 构造 |
| `test/router/router_test.go` | 修改 | 适配 JWT 新密钥/无状态身份/SSE 原样转发语义 |
| `test/router/token_usage_test.go` | 修改 | 适配 SSE 不改帧语义，增加 reasoning/预算/能力覆盖 |
| `test/service/apikey_test.go` | 修改 | 适配无外部用户表身份模型 |
| `test/service/auth_test.go` | 修改 | 适配无状态 JWT 与强 Secret 常量 |

> 为让全仓库 `git diff --check` 通过，仅额外移除了 3 个既有 `server/tests` 文件末尾的多余空行（无逻辑修改）。

## 5. 清理统计

| 指标 | 数量 | 说明 |
| --- | ---: | --- |
| 最终相对 HEAD 变更文件 | 73 | `git diff HEAD` 的 31 modified + 11 deleted，加最终未跟踪 31 文件 |
| 修改文件 | 31 | 17 个源文件/入口 + 5 个配置/文档 + 9 个测试文件 |
| 新增文件 | 31 | 14 个源文件 + 16 个测试文件 + 1 个 `config.example.yaml` |
| 从 Git 跟踪树移除 | 11 | 8 个旧源文件、1 个旧测试文件、2 个私有配置文件（本地保留） |
| 合并文件 | 2 | `database/migrate.go` → `mysql.go`；`metering/tokenizer.go` → `token.go`（后者是本次中间新增后合并） |
| 删除的旧源码声明 | 58 个函数、9 个结构体、1 个接口 | 按被删除旧文件统计，包含被新实现替代/合并的部分，并非全是互不相关的“死代码” |
| 新增第三方依赖 | 0 | `go.mod`/`go.sum` 无变化 |
| 删除第三方依赖 | 0 | 现有依赖均由代码/测试使用，`go mod tidy` 无差异 |

最终树：36 个生产 Go 文件、28 个测试文件（`go test` 顶层测试函数 100 个）。`cmd/server/main_test.go` 为唯一放在 `test/` 之外的生命周期测试。

## 6. 配置与 API 变化摘要

### 配置

- 新示例为 `config.example.yaml`、`provider.example.json`；模型示例为 `models.json` + `models.example.json`。真实 `config.yaml`/`provider.json` 不进入 Git。
- 新增必需环境变量（按部署实际）：`MODELGATE_JWT_SECRET`、`MODELGATE_MYSQL_USER`、`MODELGATE_MYSQL_PASSWORD`、`SPARK_API_KEY`、`NVIDIA_API_KEY`、`MODELSCOPE_API_KEY`；llama.cpp Key 可空。文件中的 `${VAR}` 由启动加载器展开。
- `app.jwt.secret_key` 不能再用占位/示例值；MySQL 连接池各项现在有启动期范围校验。
- 数据库新增列：`reasoning_tokens`、`response_headers`、`replayable`、`lease_expires_at`、`updated_at`。升级由 AutoMigrate 加列 + 安全 NULL 回填完成，不丢旧数据；旧 completed 行默认不可重放。

### API

- **端点/请求字段不变**：`/v1/models/spec`、`/v1/tokenize`、`/v1/chat/completions`、`/v1/usage/runs/:run`、`/v1/usage/query`、管理接口都保留。Mentorly 现有请求无需修改。
- `RunUsage` 新增 `reasoning_tokens`；非流式 `usage` 新增/归一化 `reasoning_tokens` 与 `completion_tokens_details`，原有字段保留。
- SSE 流式响应现在**不再改写或注入 usage 数据帧**；Mentorly 本来就不解析流内 usage、通过 Usage API 查询，因此不需要调整。若其他调用方依赖流内的 estimated usage 帧，需要改为查询 Usage API。
- `/v1` 的认证失败、404、405 现在统一 OpenAI 错误体；未知/越权路由字段返回 400；数据库无法确认幂等状态返回 503；无 Call ID 请求在 Pending 不可写同样 503；`/v1/tokenize` 现拒绝缺失/非法 messages、空/非法请求和超限参数。
- 非流式重放上限默认 1 MiB；超过上限后同 Call ID 返回 409 而不再调用上游；`X-Call-ID` completed streaming 重放返回 409。

## 7. 实际验证结果

在 `model-gate/` 实际执行（Go 1.27.4，`go.mod` 保持 `go 1.26.0` 不降级）：

```bash
gofmt -w cmd internal test          # gofmt -l 输出 0 个文件
go vet ./...                        # 通过
go build ./...                      # 通过
go test -count=1 ./...              # 11 个有测试包全部 ok
go test -race -count=1 ./...        # 11 个有测试包全部 ok，无 race
git diff --check                    # 通过（同时检查 staged）
```

- `go test ./...` 与 `go test -race ./...` 均无失败；`go list ./...` 列出 23 个包。
- 在临时移走本地 `config.yaml` 与 `provider.json` 的情况下再次执行全量 `go test ./...`：11 个测试包全部通过，证明测试不依赖被忽略的本机私有配置。
- 本地私有配置加载冒烟（不输出任何密钥）：`config.yaml` 加载成功，4 个 Provider、4 个模型目录项。
- 仓库级 git diff 检查中，仅额外清理了 3 个既有 server 测试文件的 EOF 空行；ModelGate 无空白错误。
- **未执行真实供应商调用**：所有 Provider/SSE/JSON 均为 `httptest` 或本地原始 TCP mock，符合安全要求；真实 Key 轮换后需要另行联调。

## 8. 最终审核清单

- [x] 所有 ModelGate 源码、测试、配置、文档已阅读并重构
- [x] 无引用/被替代文件已删除，无旧实现双轨
- [x] 无用函数/结构体/接口已随旧模块清理
- [x] 重复校验/JSON 解析/状态判断已合并
- [x] Model Runtime / Token & Usage / 基础设施职责清晰，无循环依赖
- [x] 没有 Gin 与 Model Runtime/Metering 的耦合
- [x] 没有无意义 Repository / Factory / 多层包装
- [x] Thinking 属于请求适配，不再独立服务
- [x] Spark、NVIDIA、ModelScope、llama.cpp 路由/认证/上游模型名均有 HTTP mock 测试
- [x] Token 预算覆盖 messages/tools/schema/response_format/媒体并前置校验
- [x] Usage Provider 优先/估算兜底/cached/reasoning 规则一致
- [x] Pending / Completed / Unknown 状态机由 Metering 完整拥有
- [x] Call ID 唯一范围、请求指纹、冲突/重放/数据库异常分支完整
- [x] SSE 分片/CRLF/多行 data/EOF 无换行/[DONE]/Tool Call/非法 JSON/中断/取消/缓冲上限覆盖
- [x] SSE 实时原样转发，不因解析延迟或改写数据帧
- [x] 非流式重放有 1 MiB 上限，超出不重调上游
- [x] DB 异常/查询失败不会导致重复上游调用
- [x] Pending 租约续期与过期恢复有测试，不按 created_at 误杀长流
- [x] JWT 拒绝弱/占位密钥、API Key 管理/撤销/到期正常
- [x] 用户级 Redis 限流及 Redis 故障 fail-closed 正常
- [x] 环境变量、示例配置、Git ignore、敏感文件 untracked 完成
- [x] 标准库 HTTP Server 优雅关闭与资源释放完成并有测试
- [x] README/API 契约与实现一致
- [x] `go vet` / `go build` / `go test` / `go test -race` / `git diff --check` 通过
- [x] 最终架构、调用链、文件清单、统计、风险已交付

## 9. 需要管理员在代码外完成的安全动作

1. **立即在 Spark、NVIDIA、ModelScope 控制台轮换并作废此前出现在 `provider.json`/ZIP 中的供应商 Key；在 MySQL 侧轮换被提交过的数据库凭据。** 删除文件/从索引移除不能撤销已经外泄的密钥。
2. 轮换 ModelGate 与签发方共享的 JWT Secret（本工作区已将本地 `config.yaml` 的占位 Secret 替换为随机值；但签发方 `server/config.yaml` 是本次范围外的既有跟踪配置，部署环境必须通过各自的 `MODELGATE_JWT_SECRET` / `MENTORLY_JWT_SECRET` 同步为同一个新随机值，否则旧 token 将无法验证）。
3. 不要把本地未跟踪的 `config.yaml`、`provider.json` 或 `.env*` 提交到 Git；任何已公开的旧历史值都应按已泄露处理并轮换。
4. 用新 Key 重新运行本地配置后再做真实供应商联调；本次自动化只证明 HTTP mock 层面的四 Provider 行为。
