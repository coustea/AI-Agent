// gateway_test.go 验证 ModelService 通过 provider.Build 构建的厂商代理将请求路由到正确上游、
// 注入厂商认证与会话头、隔离客户端 trailer 元数据，并在厂商 API Key 为空时省略 Authorization。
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
	"github.com/coustea/ModelGate/internal/metering"
	"github.com/coustea/ModelGate/internal/provider"
	"github.com/coustea/ModelGate/internal/repository/mysql"
	"github.com/coustea/ModelGate/internal/service"
	"go.uber.org/zap"
	"gorm.io/driver/sqlite"
	"gorm.io/gorm"
	gormlogger "gorm.io/gorm/logger"
)

type noSelection struct{}

func (noSelection) Get(context.Context, string) (string, error)  { return "", nil }
func (noSelection) Update(context.Context, string, string) error { return nil }

// TestGatewayRoutesVendorProxies 验证内置 nvidia 与 opencode-go 经 provider.Build + ModelService 的端到端路由差异：
// 路径固定为 /v1/chat/completions，认证使用 provider.json 的厂商 Key，会话头与 reasoning 字段按厂商注入。
func TestGatewayRoutesVendorProxies(t *testing.T) {
	type received struct {
		model    string
		auth     string
		path     string
		session  string
		hasThink bool
		effort   string
	}
	receivedByProvider := make(map[string]received)
	var mu sync.Mutex
	providersCfg := make(map[string]config.ProviderConfig)
	models := make([]config.ModelSpec, 0, 2)
	// 公开模型 ID 即发往上游的 model 字段；NVIDIA 使用已登记真实模型名命中 Super VL 协议档案。
	modelIDs := map[string]string{
		provider.OpenCodeGo: provider.OpenCodeGo + "/model",
		provider.NVIDIA:     "nvidia/nemotron-3.5-super-vl-120b-a12b",
	}

	for _, name := range []string{provider.OpenCodeGo, provider.NVIDIA} {
		providerName := name
		server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			body, _ := io.ReadAll(r.Body)
			var payload map[string]any
			_ = json.Unmarshal(body, &payload)
			modelName, _ := payload["model"].(string)
			effort, _ := payload["reasoning_effort"].(string)
			_, hasThink := payload["thinking"]
			mu.Lock()
			receivedByProvider[providerName] = received{
				model:    modelName,
				auth:     r.Header.Get("Authorization"),
				path:     r.URL.Path,
				session:  r.Header.Get("X-Opencode-Session"),
				hasThink: hasThink,
				effort:   effort,
			}
			mu.Unlock()
			w.Header().Set("Content-Type", "application/json")
			_, _ = io.WriteString(w, `{"id":"x","choices":[{"message":{"role":"assistant","content":"ok"}}],"usage":{"prompt_tokens":1,"completion_tokens":1}}`)
		}))
		t.Cleanup(server.Close)
		providersCfg[name] = config.ProviderConfig{BaseURL: server.URL + "/v1", APIKey: "secret-" + name}
		models = append(models, validSpec(modelIDs[name], name, true))
	}

	registry := &config.ModelRegistry{Default: modelIDs[provider.OpenCodeGo], Models: models}
	proxies, closeProxies, err := provider.Build(registry, providersCfg, zap.NewNop())
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(closeProxies)

	db, err := gorm.Open(sqlite.Open("file:gateway_routes?mode=memory&cache=shared"), &gorm.Config{
		Logger:         gormlogger.Default.LogMode(gormlogger.Silent),
		TranslateError: true,
	})
	if err != nil {
		t.Fatal(err)
	}
	sqlDB, err := db.DB()
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = sqlDB.Close() })
	if err := mysql.Migrate(db); err != nil {
		t.Fatal(err)
	}
	usage, err := metering.NewUsageRecorder(mysql.NewUsageRepository(db), time.Second, zap.NewNop())
	if err != nil {
		t.Fatal(err)
	}
	gateway, err := service.NewModelService(registry, proxies, usage, noSelection{}, 0.05, zap.NewNop())
	if err != nil {
		t.Fatal(err)
	}

	for _, name := range []string{provider.OpenCodeGo, provider.NVIDIA} {
		rec := httptest.NewRecorder()
		request := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", nil)
		request.Header.Set("X-Run-ID", "run-abc")
		selected, err := gateway.Chat(service.ChatRequest{
			Request: request,
			Input: provider.ChatRequest{
				Model:     modelIDs[name],
				Messages:  []json.RawMessage{json.RawMessage(`{"role":"user","content":"hi"}`)},
				Reasoning: "off",
			},
			UserID: "gateway-test-user", APIKeyID: 1,
		}, rec)
		if err != nil || rec.Code != http.StatusOK || selected != name {
			t.Fatalf("%s failed: selected=%q status=%d err=%v body=%s", name, selected, rec.Code, err, rec.Body.String())
		}
		mu.Lock()
		got := receivedByProvider[name]
		mu.Unlock()
		if got.model != modelIDs[name] || got.path != "/v1/chat/completions" {
			t.Fatalf("%s: unexpected upstream request: %+v", name, got)
		}
		switch name {
		case provider.OpenCodeGo:
			if got.auth != "Bearer secret-opencode-go" || got.session != "run-abc" || !got.hasThink || got.effort != "" {
				t.Fatalf("opencode-go mismatch: %+v", got)
			}
		case provider.NVIDIA:
			if got.auth != "Bearer secret-nvidia" || got.session != "" || got.hasThink || got.effort != "none" {
				t.Fatalf("nvidia mismatch: %+v", got)
			}
		}
	}
}

// TestGatewayOmitsAuthWhenProviderKeyEmpty 验证厂商 API Key 为空（本地无鉴权端点）时不发送 Authorization 头。
func TestGatewayOmitsAuthWhenProviderKeyEmpty(t *testing.T) {
	var gotAuth string
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotAuth = r.Header.Get("Authorization")
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"id":"x","choices":[]}`)
	}))
	t.Cleanup(server.Close)

	registry := &config.ModelRegistry{
		Default: "local/model",
		Models:  []config.ModelSpec{validSpec("local/model", provider.OpenCodeGo, false)},
	}
	proxies, closeProxies, err := provider.Build(registry, map[string]config.ProviderConfig{
		provider.OpenCodeGo: {BaseURL: server.URL + "/v1", APIKey: ""},
	}, zap.NewNop())
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(closeProxies)
	gateway, err := service.NewModelService(registry, proxies, nil, noSelection{}, 0.05, zap.NewNop())
	if err != nil {
		t.Fatal(err)
	}
	rec := httptest.NewRecorder()
	_, err = gateway.Chat(service.ChatRequest{
		Request: httptest.NewRequest(http.MethodPost, "/v1/chat/completions", nil),
		Input: provider.ChatRequest{
			Model:     "local/model",
			Messages:  []json.RawMessage{json.RawMessage(`{"role":"user","content":"hi"}`)},
			Reasoning: "off",
		},
		SkipUsage: true, UserID: "gateway-test-user", APIKeyID: 1,
	}, rec)
	if err != nil || rec.Code != http.StatusOK {
		t.Fatalf("chat failed: status=%d err=%v body=%s", rec.Code, err, rec.Body.String())
	}
	if gotAuth != "" {
		t.Fatalf("empty provider key must omit Authorization, got %q", gotAuth)
	}
}

// TestGatewayDropsClientTrailerMetadata 验证 Chat 构造出站请求时清除客户端 chunked/trailer 元数据并转发编译后的请求体。
func TestGatewayDropsClientTrailerMetadata(t *testing.T) {
	type receivedRequest struct {
		trailer          http.Header
		transferEncoding []string
		trailerHeader    string
		contentLength    int64
		body             map[string]json.RawMessage
	}
	received := make(chan receivedRequest, 1)
	handler := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		var fields map[string]json.RawMessage
		_ = json.Unmarshal(body, &fields)
		received <- receivedRequest{
			trailer:          r.Trailer.Clone(),
			transferEncoding: append([]string(nil), r.TransferEncoding...),
			trailerHeader:    r.Header.Get("Trailer"),
			contentLength:    r.ContentLength,
			body:             fields,
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"id":"x","choices":[],"usage":{"prompt_tokens":1,"completion_tokens":1}}`)
	})
	registry := &config.ModelRegistry{
		Default: "model-a",
		Models:  []config.ModelSpec{validSpec("model-a", provider.OpenCodeGo, false)},
	}
	gateway, err := service.NewModelService(registry, map[string]http.Handler{provider.OpenCodeGo: handler}, nil, noSelection{}, 0.05, zap.NewNop())
	if err != nil {
		t.Fatal(err)
	}

	request := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader("placeholder"))
	request.TransferEncoding = []string{"chunked"}
	request.Trailer = http.Header{"Authorization": {"client-trailer-leak"}}
	request.Header.Set("Trailer", "Authorization")
	rec := httptest.NewRecorder()
	_, err = gateway.Chat(service.ChatRequest{
		Request: request,
		Input: provider.ChatRequest{
			Model:     "model-a",
			Messages:  []json.RawMessage{json.RawMessage(`{"role":"user","content":"hi"}`)},
			Reasoning: "off",
		},
		SkipUsage: true, UserID: "gateway-test-user", APIKeyID: 1,
	}, rec)
	if err != nil || rec.Code != http.StatusOK {
		t.Fatalf("chat failed: status=%d err=%v body=%s", rec.Code, err, rec.Body.String())
	}
	got := <-received
	if got.trailerHeader != "" || len(got.trailer) != 0 {
		t.Fatalf("client trailer leaked upstream: header=%q trailer=%v", got.trailerHeader, got.trailer)
	}
	if len(got.transferEncoding) != 0 {
		t.Fatalf("client transfer encoding leaked upstream: %v", got.transferEncoding)
	}
	if got.contentLength <= 0 || string(got.body["model"]) != `"model-a"` {
		t.Fatalf("compiled request was not forwarded with explicit length: len=%d body=%v", got.contentLength, got.body)
	}
}

// TestNewModelServiceValidatesRegistry 验证缺失目录或默认模型未注册时装配阶段直接失败。
func TestNewModelServiceValidatesRegistry(t *testing.T) {
	if _, err := service.NewModelService(nil, map[string]http.Handler{}, nil, noSelection{}, 0.05, zap.NewNop()); err == nil || !strings.Contains(err.Error(), "model registry is required") {
		t.Fatalf("expected registry error, got %v", err)
	}
	registry := &config.ModelRegistry{
		Default: "missing-default",
		Models:  []config.ModelSpec{validSpec("model-a", provider.OpenCodeGo, false)},
	}
	if _, err := service.NewModelService(registry, map[string]http.Handler{provider.OpenCodeGo: http.NotFoundHandler()}, nil, noSelection{}, 0.05, zap.NewNop()); err == nil || !strings.Contains(err.Error(), "default model") {
		t.Fatalf("expected default model error, got %v", err)
	}
}

// TestNewModelServiceRequiresProxy 验证模型引用的厂商缺少代理处理器时装配阶段直接失败。
func TestNewModelServiceRequiresProxy(t *testing.T) {
	registry := &config.ModelRegistry{
		Default: "model-a",
		Models:  []config.ModelSpec{validSpec("model-a", provider.OpenCodeGo, false)},
	}
	if _, err := service.NewModelService(registry, map[string]http.Handler{}, nil, noSelection{}, 0.05, zap.NewNop()); err == nil || !strings.Contains(err.Error(), "no upstream proxy") {
		t.Fatalf("expected missing proxy error, got %v", err)
	}
}
