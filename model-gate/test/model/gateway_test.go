// gateway_test.go 验证 Model Runtime 按模型将请求路由到正确供应商并改写真实上游模型名。
package model_test

import (
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"sync"
	"testing"
	"time"

	"github.com/coustea/ModelGate/internal/config"
	"github.com/coustea/ModelGate/internal/database"
	"github.com/coustea/ModelGate/internal/metering"
	"github.com/coustea/ModelGate/internal/model"
	"github.com/coustea/ModelGate/internal/proxy"
	"go.uber.org/zap"
	"gorm.io/driver/sqlite"
	"gorm.io/gorm"
	gormlogger "gorm.io/gorm/logger"
)

// TestGatewayRoutesConfiguredProviders 覆盖 Spark、NVIDIA、ModelScope 与 llama.cpp 的模型路由。
func TestGatewayRoutesConfiguredProviders(t *testing.T) {
	providerNames := []string{"spark", "nvidia", "modelscope", "llamacpp"}
	type received struct {
		model string
		auth  string
		path  string
	}
	receivedByProvider := make(map[string]received)
	var mu sync.Mutex
	servers := make(map[string]*httptest.Server)
	providers := make(map[string]config.Provider)
	models := make(map[string]config.ModelSpec)
	for _, name := range providerNames {
		providerName := name
		server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			body, _ := io.ReadAll(r.Body)
			var payload map[string]json.RawMessage
			_ = json.Unmarshal(body, &payload)
			var modelName string
			_ = json.Unmarshal(payload["model"], &modelName)
			mu.Lock()
			receivedByProvider[providerName] = received{model: modelName, auth: r.Header.Get("Authorization"), path: r.URL.Path}
			mu.Unlock()
			w.Header().Set("Content-Type", "application/json")
			_, _ = io.WriteString(w, `{"id":"x","choices":[{"message":{"role":"assistant","content":"ok"}}],"usage":{"prompt_tokens":1,"completion_tokens":1}}`)
		}))
		servers[name] = server
		t.Cleanup(server.Close)
		providers[name] = config.Provider{BaseURL: server.URL + "/v1", APIKey: "secret-" + name}
		alias := name + "/alias"
		models[alias] = config.ModelSpec{
			Provider: name, UpstreamModel: name + "/upstream", RequestProfile: "openai",
			ContextWindow: 8192, MaxOutputTokens: 1024, Tokenizer: "heuristic",
		}
	}
	// llama.cpp 是本地服务，允许不配置 API Key。
	providers["llamacpp"] = config.Provider{BaseURL: servers["llamacpp"].URL + "/v1"}
	catalog, err := model.NewCatalog(models, providers)
	if err != nil {
		t.Fatal(err)
	}
	proxies, err := proxy.NewHandlers(providers, zap.NewNop())
	if err != nil {
		t.Fatal(err)
	}
	estimator, err := metering.NewTokenEstimator(0.05)
	if err != nil {
		t.Fatal(err)
	}
	db, err := gorm.Open(sqlite.Open("file:gateway_routes?mode=memory&cache=shared"), &gorm.Config{
		Logger: gormlogger.Default.LogMode(gormlogger.Silent),
	})
	if err != nil {
		t.Fatal(err)
	}
	sqlDB, err := db.DB()
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = sqlDB.Close() })
	if err := database.Migrate(db); err != nil {
		t.Fatal(err)
	}
	usage := &metering.UsageRecorder{DB: db, WriteTimeout: time.Second, Log: zap.NewNop()}
	gateway := model.NewGateway(catalog, estimator, usage, proxies, zap.NewNop())

	for _, name := range providerNames {
		alias := name + "/alias"
		body := []byte(`{"model":"` + alias + `","messages":[{"role":"user","content":"hi"}]}`)
		var fields map[string]json.RawMessage
		_ = json.Unmarshal(body, &fields)
		rec := httptest.NewRecorder()
		request := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewReader(body))
		selected, err := gateway.Chat(request.Context(), model.ChatRequest{
			Request: request, Body: body, Fields: fields, Model: alias,
			UserID: "gateway-test-user", APIKeyID: 1,
		}, rec)
		if err != nil {
			t.Fatalf("%s: unexpected error: %v", name, err)
		}
		if rec.Code != http.StatusOK {
			t.Fatalf("%s: unexpected status: %d %s", name, rec.Code, rec.Body.String())
		}
		if selected != name {
			t.Fatalf("%s: selected provider = %q", name, selected)
		}
		mu.Lock()
		got := receivedByProvider[name]
		mu.Unlock()
		if got.model != name+"/upstream" || got.path != "/v1/chat/completions" {
			t.Fatalf("%s: unexpected upstream request: %+v", name, got)
		}
		wantAuth := "Bearer secret-" + name
		if name == "llamacpp" {
			wantAuth = ""
		}
		if got.auth != wantAuth {
			t.Fatalf("%s: upstream auth = %q, want %q", name, got.auth, wantAuth)
		}
	}
}
