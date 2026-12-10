# ModelGate

ModelGate 是一个用 Go 和 Gin 编写的模型网关。客户端通过同一个 `POST /v1/chat/completions` 接口调用不同的 OpenAI Chat Completions 兼容服务，用 `X-Provider` 指定供应商，用请求体中的 `model` 指定该供应商提供的模型。网关统一管理上游 API Key，支持普通 JSON 响应和 SSE 流式输出。

## 快速开始

安装 Go 1.26 或更高版本，并启动 Redis（默认连接 `127.0.0.1:6379`）。仓库已包含 `config.yaml` 和 `provider.json`，在项目根目录启动网关。

```bash
git clone https://gitee.com/cousteaLsj/model-gate.git
cd model-gate
go run ./cmd/server
```

仓库配置的监听地址为 `127.0.0.1:9090`。在另一个终端检查网关是否已启动：

```bash
curl -sS http://127.0.0.1:9090/health
```

预期返回 `{"code":0,"message":"ok","data":{"status":"ok"}}`。健康检查只反映网关自身状态，供应商连通性和密钥可用性通过实际对话请求验证。

网关自身的 JSON 接口共用 `code`、`message`、`data`。成功时 `code` 为 0，失败时 `code` 为 HTTP 错误状态码，`data` 为 null。例如，`POST /v1/api-keys` 签发成功时返回 HTTP 201，客户端从 `data.api_key` 读取密钥。

## 调用对话接口

将示例中的 `model` 替换为供应商对当前账户开放的模型 ID。`X-Provider` 与 `provider.json` 的顶层键名对应。网关转发原始请求体，由供应商处理 `messages` 和模型参数。这个接口透传上游 JSON 和 SSE，通过认证后产生的转发错误沿用 OpenAI 的 `error.message`、`error.type` 格式。调用前将网关 API Key 保存到环境变量 `MODELGATE_API_KEY`。

**普通响应**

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

**流式响应**

请求体设置 `"stream": true`，并使用 `curl -N` 立即显示收到的事件。客户端断开连接时，网关会取消对应的上游请求。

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

网关在启动时从**当前工作目录**读取两个文件，修改后重启服务生效。

| 文件 | 配置项 | 说明 |
| --- | --- | --- |
| [config.yaml](config.yaml) | `app.server.host`、`port` | HTTP 监听地址和端口 |
| [config.yaml](config.yaml) | `app.api_key.secret` | 生成网关 API Key 使用的服务端密钥材料 |
| [config.yaml](config.yaml) | `app.log.level`、`path` | 仓库配置为 `debug`，日志同时写入控制台和 `./logs/app.log` |
| [config.yaml](config.yaml) | `app.log.max_size`、`max_backups`、`max_age`、`compress` | 单个日志文件上限（MB）、最多保留的旧文件数、保留天数和是否压缩 |
| [config.yaml](config.yaml) | `database.redis.host`、`port`、`db`、`pool_size` | Redis 地址、数据库和连接池大小；`pool_size: 0` 使用客户端默认值，启动时检查连接 |
| `provider.json` | `base_url`、`api_key` | 每个供应商的 API 根地址和密钥，格式见 [provider.example.json](provider.example.json) |

例如，`base_url` 为 `https://integrate.api.nvidia.com/v1` 时，网关会将请求发往 `https://integrate.api.nvidia.com/v1/chat/completions`。根地址只接受 HTTP 或 HTTPS，请勿包含完整的对话接口路径、用户名密码、查询参数或片段。

客户端的 `Authorization` 和 `Cookie` 会在转发时移除。供应商配置了 `api_key` 时，网关会设置上游请求头 `Authorization: Bearer <api_key>`。网关的 `GET /health` 为公开接口；`POST /v1/chat/completions` 和 `POST /v1/api-keys` 需要 `Authorization: Bearer <网关 API Key>`。认证复用 API Key 服务，对比 Redis 中 `apikey:current` 保存的哈希；签发新 Key 后旧 Key 立即失效。

当前签发接口用于持有有效 Key 时轮换密钥，尚未提供首个 Key 的初始化入口；Redis 中没有有效 Key 时，需要先通过受控初始化流程调用 `APIKeyService.GenerateAPIKey`。`app.api_key.secret` 是生成密钥的材料，不能直接作为 Bearer 凭据。

新增路由时，在 `internal/router/router.go` 中直接通过 `engine` 注册即可公开访问，放入 `protected` 组则自动要求认证。全局访问日志与异常恢复由 `router.Register` 统一注册。

## 响应与排错

| 现象 | 含义 |
| --- | --- |
| 401，`Missing Authorization header` / `Invalid Authorization header format` / `Invalid API Key` | 网关认证失败，检查 Bearer 请求头和当前有效 Key |
| 500，`Internal Server Error` | 认证查询 Redis 失败，可按 request_id 检查日志 |
| 400，`X-Provider header is required` | 请求缺少供应商名称 |
| 404，`provider not found` | 供应商名称与 `provider.json` 中的键名不匹配 |
| 502，`upstream request failed` | 网关访问上游时发生传输错误，可按供应商名称查看错误日志 |
| 上游返回 401、429 等状态码 | 网关透传上游响应；根据响应体检查供应商密钥、配额或限流情况 |

访问日志记录请求方法、路径、状态码、耗时、客户端 IP 和供应商名称。SSE 请求的耗时包含整个流式传输过程。

## 开发与验证

从 [服务入口](cmd/server/main.go) 可以看到配置加载、Zap 初始化和各层服务组合装配顺序。跟踪一次请求时，从 [路由注册](internal/router/router.go) 经过 [middleware](internal/middleware)，进入 [对话处理器](internal/handler/relay.go) 与 [转发服务](internal/service/relay.go)，再由 [反向代理](internal/proxy/proxy.go) 构建标准库 `httputil.ReverseProxy`，完成请求改写与响应转发。配置通过匿名字段组合直接使用 `cfg.Server`、`cfg.Logger`、`cfg.APIKey`、`cfg.Redis`，配置文件仍按 `app` 和 `database` 分组。

```bash
go test -race ./...
go vet ./...
go build -o bin/modelgate ./cmd/server
```

测试使用本地模拟上游，覆盖鉴权头替换、上游状态码透传、SSE 即时转发和客户端断开后的取消行为。构建后可在含有两个配置文件的目录运行生成的二进制。
