# ModelGate

极简的 OpenAI 兼容模型网关。接收客户端请求，按供应商改写地址与鉴权信息后转发到上游。

## 环境要求

- Go 1.26+

## 配置

编辑 `config.yaml`：

```yaml
server:
  address: "127.0.0.1:8080"
  timeout: 120          # 上游响应头超时（秒）

providers:
  nvidia:
    base_url: "https://integrate.api.nvidia.com/v1"
    api_key: ""
```

供应商 API Key 也可以通过环境变量覆盖，变量名为 `<供应商名大写>_API_KEY`，例如：

```bash
export NVIDIA_API_KEY="nvapi-xxx"
```

## 运行

```bash
go run ./cmd/server
```

`config.yaml` 需要位于启动时的工作目录中。

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| POST | `/v1/chat/completions` | 使用默认供应商（`nvidia`） |
| POST | `/providers/:provider/v1/chat/completions` | 指定供应商 |

示例：

```bash
curl http://127.0.0.1:8080/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "meta/llama-3.1-8b-instruct",
    "messages": [{"role": "user", "content": "hello"}]
  }'
```
