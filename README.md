# ModelGate

ModelGate 是一个基于 Go 与 Gin 的 OpenAI Chat Completions 兼容网关。它为多个上游模型服务提供统一入口：客户端通过 `X-Provider` 选择供应商，通过 `Authorization: Bearer <网关 Key>` 完成网关认证，由网关注入上游密钥、隔离客户端敏感请求头，并原样透传普通 JSON 或 SSE 流式响应。

> 当前版本只实现 `POST /v1/chat/completions`，不代理 `/models`、`/embeddings` 等其他 OpenAI 端点。

## 功能特性

- **统一接口**：所有供应商共用 `POST /v1/chat/completions`，请求体与 OpenAI Chat Completions 协议一致。
- **多供应商路由**：通过 `X-Provider` 匹配 `provider.json` 中的供应商，运行期不在请求链路中动态创建代理。
- **共享 API Key**：管理员签发或轮换一个共享 Key，调用方可通过公共接口领取；旧 Key 在轮换后立即失效。
- **上游密钥隔离**：客户端提供的 `Authorization`、`Cookie`、`X-Api-Key`、`Proxy-Authorization`、`X-Forwarded-For` 等请求头不会转发给上游。
- **流式响应**：支持 SSE，代理立即刷新数据；客户端断开时同步取消上游请求。
- **错误透传**：上游返回的 4xx、5xx 状态码和响应体原样透传；仅传输层失败由网关返回 502。
- **结构化日志**：Zap 统一接管应用、Gin 与标准库日志，按大小轮转，并为每个请求生成 `X-Request-ID`。
- **异常恢复**：捕获请求链路中的 panic；响应未写出时返回统一 500，已写出时中止响应而不追加错误内容。
- **启动校验**：配置、供应商 URL、Redis 连通性均在启动阶段检查，避免带着错误配置提供服务。

## 架构

```text
Client / Agent
  │  Authorization: Bearer <网关 Key>
  │  X-Provider: <供应商名称>
  ▼
Gin Engine
  ├─ HTTPLog      生成 X-Request-ID，记录访问日志
  ├─ Recovery     捕获 panic，保护响应完整性
  │
  ├─ /health
  ├─ /public/api-key ──────────────┐
  ├─ /admin/*  AdminAuthMiddleware │
  └─ /v1/*     AuthMiddleware ─────┤
                        │          ▼
                        │    APIKeyService → Redis (apikey:current)
                        ▼
                  RelayHandler → RelayService → httputil.ReverseProxy → 上游 Provider
```

一次对话请求的处理顺序：

1. `HTTPLog` 生成请求 ID，写入响应头 `X-Request-ID` 和请求 Context。
2. `AuthMiddleware` 从 Redis 读取当前共享 Key，并以常量时间比较请求中的 Bearer Key。
3. `RelayHandler` 读取 `X-Provider`，交给 `RelayService` 查表。
4. `httputil.ReverseProxy` 重写目标地址与请求头，注入供应商密钥后转发。
5. 上游状态码、响应体和 SSE 事件原样返回；传输失败返回统一 502。
6. 请求结束后记录访问日志，包含状态码、耗时、供应商和中断标记。

## 环境要求

| 依赖 | 版本 / 说明 |
| --- | --- |
| Go | 1.26 或更高版本 |
| Redis | 6.0 或更高版本，用于保存当前共享 API Key |
| 上游服务 | 任意兼容 OpenAI Chat Completions 的 HTTP(S) 服务 |

## 快速开始

### 1. 获取代码

```bash
git clone https://gitee.com/cousteaLsj/model-gate.git
cd model-gate
```

### 2. 准备配置

仓库包含 `config.yaml` 与 `provider.example.json`。先复制示例生成含密钥的本地配置：

```bash
cp provider.example.json provider.json
```

启动前至少修改以下内容：

- `config.yaml`：替换 `app.api_key.admin_key` 和 `app.api_key.secret`。
- `provider.json`：填入供应商 `base_url` 和 `api_key`；该文件已被 `.gitignore` 忽略，不会提交。

网关从**当前工作目录**读取这两个文件，因此请在项目根目录启动，或确保运行目录中存在它们。

### 3. 启动 Redis

```bash
# 本机已安装 Redis
redis-server

# 或使用 Docker
docker run -d --name modelgate-redis -p 6379:6379 redis:7-alpine
```

默认连接 `127.0.0.1:6379`、数据库 `0`。启动时网关会执行一次 `PING`，连接失败将终止启动。

### 4. 启动网关

```bash
go run ./cmd/server
```

监听地址由 `app.server.host` 和 `app.server.port` 决定，仓库配置为 `127.0.0.1:9090`。

### 5. 健康检查

```bash
curl -sS http://127.0.0.1:9090/health
```

```json
{"code":0,"message":"ok","data":{"status":"ok"}}
```

`/health` 只反映网关进程自身可处理请求，不检查 Redis 或上游连通性。

### 6. 签发并领取共享 Key

管理员凭据只用于管理接口，与调用模型使用的共享 Key 相互独立。

```bash
export MODELGATE_ADMIN_KEY='替换为 config.yaml 中的 app.api_key.admin_key'

# 签发或轮换，有效期 86400 秒；省略请求体或传 0 表示永不过期
curl -sS -X POST http://127.0.0.1:9090/admin/api-keys \
  -H "Authorization: Bearer ${MODELGATE_ADMIN_KEY}" \
  -H 'Content-Type: application/json' \
  -d '{"expires_in_seconds":86400}'
```

```json
{
  "code": 0,
  "message": "ok",
  "data": {
    "api_key": "sk-...",
    "expires_in_seconds": 86400,
    "expires_at": "2026-12-12T00:00:00+08:00"
  }
}
```

任何调用方都可以领取当前共享 Key：

```bash
curl -sS http://127.0.0.1:9090/public/api-key
```

```json
{"code":0,"message":"ok","data":{"api_key":"sk-..."}}
```

将返回的 `data.api_key` 保存为调用模型时使用的 Bearer 凭据。

### 7. 调用模型

```bash
export MODELGATE_API_KEY='sk-...'

curl -sS http://127.0.0.1:9090/v1/chat/completions \
  -H "Authorization: Bearer ${MODELGATE_API_KEY}" \
  -H 'Content-Type: application/json' \
  -H 'X-Provider: nvidia' \
  -d '{
    "model": "meta/llama-3.1-8b-instruct",
    "messages": [{"role": "user", "content": "你好"}]
  }'
```

将 `model` 替换为对应供应商实际开放的模型 ID。流式调用只需在请求体中设置 `"stream": true`，并使用 `curl -N` 关闭客户端缓冲：

```bash
curl -sS -N http://127.0.0.1:9090/v1/chat/completions \
  -H "Authorization: Bearer ${MODELGATE_API_KEY}" \
  -H 'Content-Type: application/json' \
  -H 'X-Provider: nvidia' \
  -d '{
    "model": "meta/llama-3.1-8b-instruct",
    "messages": [{"role": "user", "content": "你好"}],
    "stream": true
  }'
```

## 配置

### config.yaml

配置文件使用 Viper 严格解码：**未知字段会导致启动失败**，字段拼写错误不会被静默忽略。修改配置后需要重启服务。

| 配置项 | 类型 | 示例值 | 必填 | 说明 |
| --- | --- | --- | --- | --- |
| `app.server.host` | string | `127.0.0.1` | 是 | HTTP 监听地址，不能为空 |
| `app.server.port` | int | `9090` | 是 | HTTP 监听端口，范围 1–65535 |
| `app.api_key.secret` | string | `change-me-before-use` | 是 | 生成共享 Key 的服务端密钥材料，**不是** Bearer 凭据 |
| `app.api_key.admin_key` | string | `change-admin-key-before-use` | 是 | 管理员 Bearer 凭据；必须是单个不含空白的 token，部署前必须替换 |
| `app.log.level` | string | `debug` | 是 | Zap 日志级别：`debug`、`info`、`warn`、`error`、`dpanic`、`panic`、`fatal` |
| `app.log.path` | string | `./logs/app.log` | 是 | 日志文件路径，相对当前工作目录 |
| `app.log.max_size` | int | `100` | 是 | 单个日志文件上限（MB），必须大于 0 |
| `app.log.max_backups` | int | `10` | 否 | 最多保留的旧日志文件数，`0` 表示不限制 |
| `app.log.max_age` | int | `30` | 否 | 旧日志保留天数，`0` 表示不限制 |
| `app.log.compress` | bool | `true` | 否 | 是否压缩轮转后的旧日志 |
| `database.redis.host` | string | `127.0.0.1` | 是 | Redis 地址 |
| `database.redis.port` | int | `6379` | 是 | Redis 端口，范围 1–65535 |
| `database.redis.db` | int | `0` | 否 | Redis 数据库编号，必须为非负整数 |
| `database.redis.pool_size` | int | `0` | 否 | 连接池大小；`0` 使用 go-redis 默认值，不能为负数 |

当前 Redis 配置只支持地址、数据库和连接池，不支持用户名、密码或 TLS。

### provider.json

`provider.json` 不纳入版本控制，运行前从 [provider.example.json](provider.example.json) 复制并填写真实密钥。它是一个以供应商名称为键的 JSON 对象：

```json
{
  "nvidia": {
    "base_url": "https://integrate.api.nvidia.com/v1",
    "api_key": "YOUR_UPSTREAM_API_KEY"
  },
  "spark": {
    "base_url": "https://maas-api.cn-huabei-1.xf-yun.com/v2",
    "api_key": "YOUR_UPSTREAM_API_KEY"
  }
}
```

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| 顶层键名 | string | 是 | 供应商名称，必须与请求头 `X-Provider` 完全一致（区分大小写），不能为空或包含首尾空白 |
| `base_url` | string | 是 | 上游 API 根地址，只接受 `http` 或 `https` |
| `api_key` | string | 否 | 上游 Bearer 密钥；为空时不向上游发送 `Authorization` |

`base_url` 的校验规则：

- 必须包含主机名，不能是相对路径。
- 不允许包含用户名、密码、查询参数或 URL 片段。
- 不允许以 `/chat/completions` 结尾，网关会自动追加该路径。
- 保留 `/v1`、`/api/v1` 等前缀，末尾斜杠会被忽略。

例如 `base_url` 为 `https://integrate.api.nvidia.com/v1` 时，实际转发地址为 `https://integrate.api.nvidia.com/v1/chat/completions`。

## API 参考

### 通用约定

除 `/v1/chat/completions` 外，网关自身接口统一返回：

```json
{
  "code": 0,
  "message": "ok",
  "data": {}
}
```

- 成功时 `code` 为 `0`。
- 失败时 `code` 为 HTTP 状态码，`data` 为 `null`。
- 每个响应都包含网关生成的 `X-Request-ID`。
- 未注册的路径或方法统一返回 404。
- 密钥相关响应设置 `Cache-Control: no-store`。

`/v1/chat/completions` 在**认证通过后**产生的本地错误（缺少或未知供应商、内部错误、panic）使用 OpenAI 错误结构：

```json
{
  "error": {
    "message": "provider not found",
    "type": "invalid_request_error"
  }
}
```

认证失败发生在进入该路由处理器之前，因此仍使用通用 `code`/`message`/`data` 结构。

### GET /health

健康检查，无需认证。

**响应 200**

```json
{"code":0,"message":"ok","data":{"status":"ok"}}
```

该接口不访问 Redis 或供应商，适合作为存活探针。

### GET /public/api-key

返回当前共享 Key，无需认证。该接口只读取，不生成、不轮换、不延长有效期。

**响应 200**

```json
{"code":0,"message":"ok","data":{"api_key":"sk-..."}}
```

**响应 503**：当前没有可领取的 Key，或 Key 已过期。

```json
{
  "code": 503,
  "message": "api key is not available; administrator must generate one",
  "data": null
}
```

**响应 500**：查询 Redis 失败。

> 该接口不鉴权。任何能访问网关的网络客户端都可以取得当前共享 Key；生产环境应通过网络策略限制访问来源。

### POST /admin/api-keys

签发或轮换当前共享 Key，需要管理员 Bearer 凭据。签发成功后旧 Key 立即失效。

**请求头**

| 请求头 | 必填 | 说明 |
| --- | --- | --- |
| `Authorization` | 是 | `Bearer <app.api_key.admin_key>` |
| `Content-Type` | 否 | 请求体为 JSON 时设为 `application/json` |

**请求体**（可省略）

```json
{
  "expires_in_seconds": 86400
}
```

- `expires_in_seconds` 为 0 或省略时表示永不过期。
- 必须是非负整数，且不能导致 `time.Duration` 溢出。

**响应 201**

```json
{
  "code": 0,
  "message": "ok",
  "data": {
    "api_key": "sk-...",
    "expires_in_seconds": 86400,
    "expires_at": "2026-12-12T00:00:00+08:00"
  }
}
```

永不过期时响应中不包含 `expires_at`。

**常见错误**

| 状态码 | 消息 | 原因 |
| --- | --- | --- |
| 400 | `invalid request body` | JSON 格式错误 |
| 400 | `expires_in_seconds must be a valid non-negative integer` | 负数或溢出 |
| 401 | `Invalid administrator credential` | 管理员凭据错误 |
| 500 | `failed to generate api key` | 写入 Redis 失败 |

管理员接口不依赖当前共享 Key，因此可以在 Redis 中尚无 Key 时完成首次签发。

### POST /v1/chat/completions

转发 OpenAI Chat Completions 请求，需要共享 Key 的 Bearer 凭据。

**请求头**

| 请求头 | 必填 | 说明 |
| --- | --- | --- |
| `Authorization` | 是 | `Bearer <共享 Key>` |
| `X-Provider` | 是 | `provider.json` 中的供应商名称，首尾空格会被忽略，匹配区分大小写 |
| `Content-Type` | 建议 | 网关固定以 `application/json` 转发请求体 |

**请求体**

请求体不解码、不重写，原样转发给上游；`model`、`messages`、`stream`、`temperature` 等参数均由上游解释。客户端查询参数会保留。

**转发行为**

- 目标地址固定为供应商 `base_url` + `/chat/completions`，不会使用客户端提供的路径。
- 网关重建上游请求头，只主动设置 `Content-Type`、`Accept`、必要的 `Content-Encoding` 和供应商 `Authorization`。
- 客户端 `Authorization`、`Cookie`、`X-Api-Key`、`Proxy-Authorization`、`X-Forwarded-For` 不会泄漏给上游。
- 上游返回的状态码、响应体和业务响应头原样透传。
- 上游的 `X-Request-ID` 会被移除，响应中只保留网关生成的请求 ID。
- SSE 响应额外设置 `X-Accel-Buffering: no`，并立即刷新数据。
- 客户端断开连接时，网关取消对应的上游请求。
- 上游传输失败返回 502；上游正常返回的 4xx、5xx 不会转换成网关错误。

**普通响应示例**

```bash
curl -sS http://127.0.0.1:9090/v1/chat/completions \
  -H "Authorization: Bearer ${MODELGATE_API_KEY}" \
  -H 'Content-Type: application/json' \
  -H 'X-Provider: nvidia' \
  -d '{
    "model": "meta/llama-3.1-8b-instruct",
    "messages": [{"role": "user", "content": "你好"}]
  }'
```

成功时响应体由上游决定，网关不改写。

**本地错误示例**

缺少供应商：

```json
{"error":{"message":"X-Provider header is required","type":"invalid_request_error"}}
```

未知供应商：

```json
{"error":{"message":"provider not found","type":"invalid_request_error"}}
```

上游连接失败：

```json
{"error":{"message":"upstream request failed","type":"upstream_error"}}
```

**流式响应**

请求体设置 `"stream": true`，并使用 `curl -N`：

```bash
curl -sS -N http://127.0.0.1:9090/v1/chat/completions \
  -H "Authorization: Bearer ${MODELGATE_API_KEY}" \
  -H 'Content-Type: application/json' \
  -H 'X-Provider: nvidia' \
  -d '{
    "model": "meta/llama-3.1-8b-instruct",
    "messages": [{"role": "user", "content": "你好"}],
    "stream": true
  }'
```

若上游在流式传输中途异常断开，网关会中止下游连接，客户端读取响应时会得到错误而不是正常 EOF；访问日志中 `response_interrupted` 为 `true`。

### 状态码与错误

| 状态码 | 消息 / 场景 | 响应结构 |
| --- | --- | --- |
| 200 | 健康检查、领取 Key、对话成功 | 通用结构或上游响应 |
| 201 | 管理员签发 Key 成功 | 通用结构 |
| 400 | `X-Provider header is required` | OpenAI 错误结构 |
| 400 | `invalid request body` | 通用结构 |
| 400 | `expires_in_seconds must be a valid non-negative integer` | 通用结构 |
| 401 | `Missing Authorization header` | 通用结构 |
| 401 | `Invalid Authorization header format` | 通用结构 |
| 401 | `Invalid API Key` | 通用结构 |
| 401 | `Invalid administrator credential` | 通用结构 |
| 404 | `provider not found` | OpenAI 错误结构 |
| 404 | `route not found` | 通用结构 |
| 500 | `Internal Server Error`（认证查询 Redis 失败） | 通用结构 |
| 500 | `internal server error`（对话内部错误或 panic） | OpenAI 错误结构 |
| 500 | `failed to generate api key` / `failed to get api key` | 通用结构 |
| 502 | `upstream request failed` | OpenAI 错误结构 |
| 503 | `api key is not available; administrator must generate one` | 通用结构 |
| 上游 4xx / 5xx | 上游原始错误 | 上游响应体，原样透传 |

## API Key 生命周期

```text
管理员 POST /admin/api-keys
        │
        │ 使用 app.api_key.secret + 32 字节随机熵生成 sk-...
        ▼
Redis SET apikey:current <明文 Key> [EX <ttl>]
        │
        ├─ GET /public/api-key            读取当前 Key，不续期
        └─ POST /v1/chat/completions      常量时间比较当前 Key
```

- 系统中同时只有一个有效共享 Key，保存在 Redis 的 `apikey:current`。
- 为支持公共领取，Redis 中保存的是**明文 Key**，不是哈希。
- 有效期由 Redis TTL 控制；`0` 表示永不过期。
- 签发新 Key 会原子覆盖旧 Key，旧 Key 立即失效。
- 公共领取不会生成、轮换或延长 Key 的有效期。
- 升级前保存的旧哈希值无法还原，会被视为不可用，需要管理员重新签发。
- 多实例部署共享同一个 Redis 时，所有实例看到的是同一个当前 Key；各实例的 `app.api_key.admin_key` 应保持一致，`app.api_key.secret` 也建议保持一致，避免不同实例的生成规则不一致。

## 日志与可观测性

日志同时输出到标准输出和 `app.log.path` 指定的文件，使用 lumberjack 按大小轮转。

**接管范围**

- 应用日志：通过显式注入的 `*zap.Logger` 输出。
- Gin 启动信息和错误输出：分别重定向到 `gin.DefaultWriter` 和 `gin.DefaultErrorWriter`。
- 标准库 `log` 输出：重定向到 Zap 的 Error 级别。
- 配置加载前的引导日志：使用 Zap 生产配置输出到标准错误。

**访问日志字段**

| 字段 | 说明 |
| --- | --- |
| `request_id` | 网关生成的请求 ID，与响应头 `X-Request-ID` 一致 |
| `method` | HTTP 方法 |
| `path` | 请求路径，不包含查询字符串 |
| `status` | 最终响应状态码 |
| `latency` | 请求总耗时；SSE 包含整个流式传输过程 |
| `client_ip` | 客户端 IP |
| `provider` | 去空格后的 `X-Provider` 请求头 |
| `response_interrupted` | 响应是否在写出后中断 |

**不记录的内容**

- `Authorization`、API Key、管理员凭据。
- 请求体和响应体。
- 客户端 Cookie。

**日志级别**

`app.log.level` 控制全局级别。生产环境建议使用 `info` 或 `warn`，避免记录每个请求的 `relay request` 调试日志。

**Gin 模式**

默认 Gin 处于 debug 模式，会输出路由注册信息。生产环境建议：

```bash
export GIN_MODE=release
```

## 安全说明

- **部署前替换所有示例凭据**：`app.api_key.admin_key`、`app.api_key.secret` 以及 `provider.json` 中的上游 `api_key`。
- **区分三类凭据**：
  - `app.api_key.admin_key`：管理员 Bearer 凭据，只用于 `/admin/api-keys`。
  - 共享 Key：调用方 Bearer 凭据，只用于 `/v1/chat/completions`。
  - 供应商 `api_key`：网关访问上游时使用，不会返回给客户端。
- **`app.api_key.secret` 不是 Bearer 凭据**，泄露后应同时轮换该 secret 和已签发的共享 Key。
- **限制公共领取接口**：`/public/api-key` 不鉴权，任何能访问网关的客户端都能取得共享 Key。生产环境应通过防火墙、反向代理规则或内网隔离限制访问。
- **保护 Redis**：共享 Key 以明文保存在 Redis 中，应限制 Redis 网络访问并配置合适的持久化与备份策略。
- **使用 HTTPS**：网关自身只监听 HTTP，生产环境应在可信反向代理后启用 TLS。
- **保护配置文件**：`provider.json` 含上游密钥，应限制文件权限；不要把真实密钥提交到公开仓库。
- **限制请求体大小**：网关当前未限制请求体大小，建议在反向代理层配置上限。
- **客户端 IP**：网关启动时禁用了代理信任（`SetTrustedProxies(nil)`），`client_ip` 记录的是直接连接的对端地址。部署在反向代理后时，该字段通常为代理地址。

## 项目结构

```text
.
├── cmd/server/main.go          启动入口：配置、日志、Redis、服务与路由装配
├── config.yaml                 网关运行配置
├── provider.example.json       供应商配置示例（复制为 provider.json 后填写）
├── internal/
│   ├── config/                 配置加载、严格解码与校验
│   ├── database/               Redis 客户端与启动连通性检查
│   ├── logger/                 Zap 初始化、日志轮转、Gin/标准库接管、请求 ID
│   ├── middleware/             访问日志、异常恢复、共享 Key 认证、管理员认证
│   ├── router/                 路由注册与中间件分组
│   ├── handler/                HTTP 处理器：健康检查、Key 签发/领取、对话转发
│   ├── service/                API Key 生命周期与供应商代理表
│   ├── proxy/                  上游 URL 校验、请求改写、SSE 与错误处理
│   └── response/               通用 JSON 响应与 OpenAI 错误体
├── go.mod
└── go.sum
```

`provider.json` 含上游密钥，已加入 `.gitignore`，仅保留在本地运行目录。

## 开发与测试

```bash
# 下载依赖
go mod download

# 构建
go build ./...

# 静态检查
go vet ./...

# 单元测试与端到端测试
go test ./...

# 竞态检测
go test -race ./...
```

测试不依赖外部 Redis 或真实供应商：Redis 通过 hook 模拟，上游通过 `httptest` 启动本地服务。覆盖范围包括：

- 配置严格解码、字段校验和默认配置文件加载。
- 健康检查、404、供应商缺失与未知供应商。
- 认证失败、Key 轮换、公共领取和 Redis 故障。
- 请求路径、查询参数、请求体与上游状态码透传。
- 客户端敏感请求头隔离与上游密钥注入。
- SSE 首事件即时刷新、客户端断开取消上游、流中断处理。
- 访问日志、请求 ID 关联、panic 恢复与响应中断标记。

构建发布版本：

```bash
go build -trimpath -ldflags="-s -w" -o bin/modelgate ./cmd/server
```

在包含 `config.yaml` 与 `provider.json` 的目录运行：

```bash
./bin/modelgate
```

## 部署建议

- 使用非 root 用户运行，配置文件权限设为 `0600`。
- 设置 `GIN_MODE=release`，减少框架调试输出。
- 在反向代理后启用 HTTPS，并为 SSE 关闭响应缓冲，例如 Nginx：

  ```nginx
  location /v1/chat/completions {
      proxy_pass http://127.0.0.1:9090;
      proxy_http_version 1.1;
      proxy_set_header Connection "";
      proxy_buffering off;
      proxy_read_timeout 3600s;
  }
  ```

- 将 Redis 放在私有网络，限制来源地址。
- 使用 `/health` 作为存活探针；它不检查 Redis 和上游，因此不要把它当作完整的业务健康检查。
- 当前版本未实现优雅停机，重启会中断进行中的请求（包括 SSE），建议在低峰期发布。
- 多实例部署时共享 Redis；所有实例的管理员凭据应保持一致，生成 secret 也建议保持一致。

## 已知限制

- 只支持一个全局共享 Key，不区分调用方身份，也没有配额、限流或按用户审计。
- `/public/api-key` 无鉴权，不适合直接暴露在公网。
- 健康检查不验证 Redis 和上游供应商。
- Redis 配置不支持用户名、密码和 TLS。
- 配置只在启动时加载，修改后需要重启。
- 未内置 TLS、CORS、请求体大小限制和优雅停机。
- 未代理 OpenAI 的其他端点，仅支持 Chat Completions。

## 排错

| 现象 | 排查方向 |
| --- | --- |
| 启动时报 `read config` 或 `read provider config` | 确认从包含 `config.yaml` 和 `provider.json` 的目录启动 |
| 启动时报 `decode config` 或未知字段 | 配置项拼写错误；Viper 使用严格解码，不会忽略未知字段 |
| 启动时报 `ping redis` | 检查 Redis 是否运行、地址、端口和数据库编号是否正确 |
| 启动时报 `invalid provider base_url` | 检查 `base_url` 是否为 HTTP(S)、是否包含查询参数、认证信息或 `/chat/completions` |
| 401 `Missing Authorization header` | 请求缺少 `Authorization` 请求头 |
| 401 `Invalid Authorization header format` | 请求头不是 `Bearer <token>` 格式 |
| 401 `Invalid API Key` | Key 错误、已轮换或已过期；重新领取当前 Key |
| 401 `Invalid administrator credential` | 管理员 Key 与 `app.api_key.admin_key` 不一致 |
| 503 `api key is not available` | 尚未签发或已过期；管理员调用 `POST /admin/api-keys` |
| 400 `X-Provider header is required` | 请求缺少 `X-Provider` 或值为空 |
| 404 `provider not found` | 供应商名称与 `provider.json` 顶层键名不一致，注意大小写 |
| 502 `upstream request failed` | 上游地址不可达、DNS 失败、连接被拒绝或 TLS 握手失败；按 `request_id` 查看日志 |
| 上游返回 401 / 429 / 5xx | 网关原样透传；检查供应商密钥、配额和限流 |
| SSE 数据成批到达 | 反向代理开启了缓冲；关闭 `proxy_buffering`，并确认响应头包含 `X-Accel-Buffering: no` |
| 日志中没有请求记录 | 检查日志级别、日志文件权限和运行目录 |
| `client_ip` 都是同一个地址 | 网关禁用了代理信任；在反向代理后运行时记录的是代理地址 |
