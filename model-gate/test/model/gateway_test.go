// gateway_test.go 验证 ModelService 按模型将请求路由到正确供应商并改写真实上游模型名，
// 同时验证出站请求清除客户端 chunked/trailer 元数据并使用显式 Content-Length。
package model_test

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/coustea/ModelGate/internal/config"
	"github.com/coustea/ModelGate/internal/llm"
	"github.com/coustea/ModelGate/internal/metering"
	"github.com/coustea/ModelGate/internal/proxy"
	"github.com/coustea/ModelGate/internal/repository/mysql"
	"github.com/coustea/ModelGate/internal/service"
	"go.uber.org/zap"
	"gorm.io/driver/sqlite"
	"gorm.io/gorm"
	gormlogger "gorm.io/gorm/logger"
)

// noSelection 为服务级路由测试提供空选择；模型由请求显式指定。
type noSelection struct{}

// Get 返回空字符串，模拟用户尚未保存当前模型选择。
func (noSelection) Get(context.Context, string) (string, error) { return "", nil }

// Update 忽略写入并返回 nil，满足只读路由测试所需的选择存储接口。
func (noSelection) Update(context.Context, string, string) error { return nil }

// TestGatewayRoutesConfiguredProviders 验证不同连接配置都按统一请求路由到正确上游。
func TestGatewayRoutesConfiguredProviders(t *testing.T) {
	// 覆盖带密钥的远端供应商与无密钥本地供应商，确认路由不按名称做特殊分支。
	providerNames := []string{"spark", "nvidia", "modelscope", "llamacpp"}
	// 记录上游实际收到的模型名、认证头与路径，便于逐供应商核对改写与注入结果。
	type received struct {
		model string
		auth  string
		path  string
	}
	// handler 在独立 goroutine 写入观测结果，测试主 goroutine 读取时需共享互斥锁。
	receivedByProvider := make(map[string]received)
	var mu sync.Mutex
	// 为每个供应商启动独立假上游，并分别登记代理配置与模型路由。
	servers := make(map[string]*httptest.Server)
	providers := make(map[string]config.Provider)
	models := make(map[string]config.ModelSpec)
	for _, name := range providerNames {
		// 显式固定当前供应商名，供闭包内 handler 记录观测结果。
		providerName := name
		// 假上游解析请求体中的 model，并记录认证头与请求路径。
		server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			body, _ := io.ReadAll(r.Body)
			var payload map[string]json.RawMessage
			_ = json.Unmarshal(body, &payload)
			var modelName string
			_ = json.Unmarshal(payload["model"], &modelName)
			// 写入共享观测表时加锁，测试末尾断言也使用同一把锁。
			mu.Lock()
			receivedByProvider[providerName] = received{model: modelName, auth: r.Header.Get("Authorization"), path: r.URL.Path}
			mu.Unlock()
			// 返回带 usage 的最小 OpenAI JSON 响应，满足服务转发与计量解析。
			w.Header().Set("Content-Type", "application/json")
			_, _ = io.WriteString(w, `{"id":"x","choices":[{"message":{"role":"assistant","content":"ok"}}],"usage":{"prompt_tokens":1,"completion_tokens":1}}`)
		}))
		// 保存假上游并注册清理，同时为该供应商建立带独立密钥的代理与模型路由。
		servers[name] = server
		t.Cleanup(server.Close)
		providers[name] = config.Provider{BaseURL: server.URL + "/v1", APIKey: "secret-" + name}
		alias := name + "/alias"
		// 模型能力声明满足服务预检，并直接携带该模型自身的输出字段与思考模式参数。
		spec := config.ModelSpec{
			ID: alias, Provider: name, UpstreamModel: name + "/upstream",
			Inputs: []string{"text"}, ContextWindow: 8192, MaxOutputTokens: 1024,
			OutputLimitField: "max_tokens",
			Reasoning: map[string]map[string]any{
				"off":  {"thinking.type": "disabled"},
				"low":  {"thinking.type": "enabled", "reasoning_effort": "low"},
				"high": {"thinking.type": "enabled", "reasoning_effort": "high"},
				"max":  {"thinking.type": "enabled", "reasoning_effort": "max"},
			},
		}
		// 目录中的公开别名通过 Provider 字段关联到同名供应商反向代理。
		models[alias] = spec
	}
	// APIKey 为空时（此处为 llamacpp 假上游）代理不发送 Authorization 头。
	providers["llamacpp"] = config.Provider{BaseURL: servers["llamacpp"].URL + "/v1"}
	// 用统一路由和供应商配置构建目录，任何引用不一致都会在此暴露。
	catalog, err := llm.NewCatalog(models, providers)
	if err != nil {
		t.Fatal(err)
	}
	// 为所有供应商构建真实反向代理，验证 ModelService 按 provider 名分发请求。
	proxies, closeProxies, err := proxy.NewHandlers(providers, zap.NewNop())
	if err != nil {
		t.Fatal(err)
	}
	// 测试结束关闭共享传输层的空闲连接。
	t.Cleanup(closeProxies)
	// 使用内存 SQLite 承载 Usage 表，静默 SQL 日志并开启错误翻译。
	db, err := gorm.Open(sqlite.Open("file:gateway_routes?mode=memory&cache=shared"), &gorm.Config{
		Logger:         gormlogger.Default.LogMode(gormlogger.Silent),
		TranslateError: true,
	})
	if err != nil {
		t.Fatal(err)
	}
	// 取出底层 SQL 连接，以便测试结束时显式关闭并释放内存数据库。
	sqlDB, err := db.DB()
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = sqlDB.Close() })
	// 创建 Usage 记录所需表结构，使计量路径能在测试中正常写入。
	if err := mysql.Migrate(db); err != nil {
		t.Fatal(err)
	}
	// UsageRecorder 使用 1s 写超时并挂载 mysql 包仓储（测试用 SQLite 内存库），验证请求经过真实计量接线。
	usage, err := metering.NewUsageRecorder(mysql.NewUsageRepository(db), time.Second, zap.NewNop())
	if err != nil {
		t.Fatal(err)
	}
	// 注入目录、计量器、代理和空选择，安全比例 0.05 供上下文预算校验使用。
	gateway, err := service.NewModelService(catalog, usage, proxies, noSelection{}, "", 0.05, zap.NewNop())
	if err != nil {
		t.Fatal(err)
	}

	for _, name := range providerNames {
		// 每个显式模型别名都应选中其声明的供应商并改写为对应上游模型名。
		alias := name + "/alias"
		rec := httptest.NewRecorder()
		// 请求对象作为上下文载体，Chat 会克隆并替换为编译后的请求体。
		request := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", nil)
		// 以显式模型名调用 Chat，预期返回实际选中的供应商名且响应 200。
		selected, err := gateway.Chat(service.ChatRequest{
			Request: request,
			Input: llm.ChatRequest{
				Model: alias, Messages: []json.RawMessage{json.RawMessage(`{"role":"user","content":"hi"}`)},
				Reasoning: "off",
			},
			UserID: "gateway-test-user", APIKeyID: 1,
		}, rec)
		// 路由、代理或计量任一环节失败都应直接暴露错误。
		if err != nil {
			t.Fatalf("%s: unexpected error: %v", name, err)
		}
		// 非 200 说明编译、代理转发或响应写回链路存在异常。
		if rec.Code != http.StatusOK {
			t.Fatalf("%s: unexpected status: %d %s", name, rec.Code, rec.Body.String())
		}
		// 返回值用于访问日志，必须与模型声明的供应商一致。
		if selected != name {
			t.Fatalf("%s: selected provider = %q", name, selected)
		}
		// 读取当前供应商的上游观测结果，加锁避免与 handler 写入产生数据竞争。
		mu.Lock()
		got := receivedByProvider[name]
		mu.Unlock()
		// 上游模型名应已从公开别名改写为 name/upstream，路径保留 /v1/chat/completions。
		if got.model != name+"/upstream" || got.path != "/v1/chat/completions" {
			t.Fatalf("%s: unexpected upstream request: %+v", name, got)
		}
		// 带密钥供应商应收到 Bearer 凭据；无密钥供应商不得携带 Authorization 头。
		wantAuth := "Bearer secret-" + name
		if name == "llamacpp" {
			wantAuth = ""
		}
		// 认证头不符说明密钥注入或空密钥省略逻辑有误。
		if got.auth != wantAuth {
			t.Fatalf("%s: upstream auth = %q, want %q", name, got.auth, wantAuth)
		}
	}
}

// TestGatewayDropsClientTrailerMetadata 验证 Chat 构造出站请求时清除客户端 chunked/trailer 元数据，
// 即便供应商处理器不是标准反向代理，也不会把客户端 Trailer 声明带入上游请求。
func TestGatewayDropsClientTrailerMetadata(t *testing.T) {
	// 记录上游看到的 trailer、传输编码、Trailer 头、正文长度与解析后的请求体。
	type receivedRequest struct {
		trailer          http.Header
		transferEncoding []string
		trailerHeader    string
		contentLength    int64
		body             map[string]json.RawMessage
	}
	// 带缓冲 channel 接收上游观测结果，避免 handler 阻塞测试主 goroutine。
	received := make(chan receivedRequest, 1)
	// 直接注入内存 handler 代替真实反向代理，检验 Chat 本身是否清理客户端元数据。
	handler := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		var fields map[string]json.RawMessage
		_ = json.Unmarshal(body, &fields)
		// 发送观测快照前复制 Header 与切片，防止请求回收后数据被复用改写。
		received <- receivedRequest{
			trailer:          r.Trailer.Clone(),
			transferEncoding: append([]string(nil), r.TransferEncoding...),
			trailerHeader:    r.Header.Get("Trailer"),
			contentLength:    r.ContentLength,
			body:             fields,
		}
		// 返回最小成功 JSON，让 Chat 完成响应写回。
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"id":"x","choices":[],"usage":{"prompt_tokens":1,"completion_tokens":1}}`)
	})
	// 注册单模型 model-a，其参数直接写在模型规格内，供应商 test 由上面的内存 handler 模拟。
	catalog, err := llm.NewCatalog(map[string]config.ModelSpec{
		"model-a": {
			ID: "model-a", Provider: "test", UpstreamModel: "upstream-a",
			Inputs: []string{"text"}, ContextWindow: 8192, MaxOutputTokens: 1024,
			OutputLimitField: "max_tokens",
			Reasoning: map[string]map[string]any{
				"off":  {"thinking.type": "disabled"},
				"low":  {"thinking.type": "enabled", "reasoning_effort": "low"},
				"high": {"thinking.type": "enabled", "reasoning_effort": "high"},
				"max":  {"thinking.type": "enabled", "reasoning_effort": "max"},
			},
		},
	}, map[string]config.Provider{"test": {}})
	if err != nil {
		t.Fatal(err)
	}
	// usage 传 nil 且请求 SkipUsage，跳过计量路径以聚焦出站请求隔离。
	gateway, err := service.NewModelService(catalog, nil, map[string]http.Handler{"test": handler}, noSelection{}, "", 0.05, zap.NewNop())
	if err != nil {
		t.Fatal(err)
	}

	// 构造带占位正文的入站请求，随后手工注入 chunked 与 trailer 元数据。
	request := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader("placeholder"))
	// 声明 chunked 传输编码，模拟流式客户端入站。
	request.TransferEncoding = []string{"chunked"}
	// 注入 Authorization trailer，模拟客户端企图通过 trailer 泄漏或覆盖上游头。
	request.Trailer = http.Header{"Authorization": {"client-trailer-leak"}}
	// 显式声明 Trailer 头，覆盖标准库按 chunked trailer 语义处理的常见路径。
	request.Header.Set("Trailer", "Authorization")
	rec := httptest.NewRecorder()
	// 调用 Chat 转发请求；SkipUsage 避免依赖 Usage 记录器而专注头隔离。
	_, err = gateway.Chat(service.ChatRequest{
		Request: request,
		Input: llm.ChatRequest{
			Model:     "model-a",
			Messages:  []json.RawMessage{json.RawMessage(`{"role":"user","content":"hi"}`)},
			Reasoning: "off",
		},
		SkipUsage: true, UserID: "gateway-test-user", APIKeyID: 1,
	}, rec)
	if err != nil {
		t.Fatal(err)
	}
	// 非 200 表示上游响应未被正常写回。
	if rec.Code != http.StatusOK {
		t.Fatalf("chat failed: %d %s", rec.Code, rec.Body.String())
	}
	// 读取上游 handler 发回的观测快照，后续断言均针对这份快照。
	got := <-received
	// Trailer 声明与 trailer 值都不得出现在上游请求中，防止客户端私有头越界。
	if got.trailerHeader != "" || len(got.trailer) != 0 {
		t.Fatalf("client trailer leaked upstream: header=%q trailer=%v", got.trailerHeader, got.trailer)
	}
	// 出站请求不应沿用客户端 TransferEncoding，而应由显式长度描述正文。
	if len(got.transferEncoding) != 0 {
		t.Fatalf("client transfer encoding leaked upstream: %v", got.transferEncoding)
	}
	// 编译后的正文必须有显式正长度，且模型名已改写为 upstream-a。
	if got.contentLength <= 0 || string(got.body["model"]) != `"upstream-a"` {
		t.Fatalf("compiled request was not forwarded with explicit length: len=%d body=%v", got.contentLength, got.body)
	}
}
