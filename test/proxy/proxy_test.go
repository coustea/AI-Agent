// proxy_test.go 验证供应商根地址合法性检查、对话接口路径拼接及反向代理注入日志行为。

package proxy_test

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/coustea/ModelGate/internal/config"
	"github.com/coustea/ModelGate/internal/logger"
	"github.com/coustea/ModelGate/internal/proxy"
	"go.uber.org/zap"
	"go.uber.org/zap/zaptest/observer"
)

// TestChatCompletionsURL 验证合法地址可构建代理，并检查不受支持的 URL 配置会被拒绝。
func TestChatCompletionsURL(t *testing.T) {
	for _, tc := range []struct {
		name, baseURL string
		valid         bool
	}{
		{"root", "https://upstream.test", true},
		{"API prefix", "https://upstream.test/api/v1/", true},
		{"full endpoint", "https://upstream.test/v1/chat/completions/", false},
		{"missing URL", " ", false},
		{"missing host", "/v1", false},
		{"unsupported scheme", "ftp://upstream.test", false},
		{"embedded credentials", "https://user@upstream.test", false},
		{"query", "https://upstream.test/v1?region=test", false},
		{"fragment", "https://upstream.test/v1#chat", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			_, err := proxy.NewHandlers(map[string]config.Provider{
				"demo": {BaseURL: tc.baseURL},
			}, zap.NewNop())
			if tc.valid && err != nil {
				t.Fatal(err)
			}
			if !tc.valid && err == nil {
				t.Fatalf("expected %q to be rejected", tc.baseURL)
			}
		})
	}
}

// TestProxyErrorHandlerLogging 验证反向代理直接使用注入日志器并自动合并 provider 与 request_id。
func TestProxyErrorHandlerLogging(t *testing.T) {
	upstream := httptest.NewServer(http.NotFoundHandler())
	upstream.Close()

	core, logs := observer.New(zap.DebugLevel)
	proxies, err := proxy.NewHandlers(map[string]config.Provider{
		"demo": {BaseURL: upstream.URL},
	}, zap.New(core))
	if err != nil {
		t.Fatal(err)
	}

	ctx := logger.WithRequestID(t.Context(), "req-proxy-test")
	req := httptest.NewRequestWithContext(ctx, http.MethodPost, "/v1/chat/completions", strings.NewReader(`{}`))
	rec := httptest.NewRecorder()
	proxies["demo"].ServeHTTP(rec, req)

	if rec.Code != http.StatusBadGateway {
		t.Fatalf("got status %d, want 502", rec.Code)
	}
	entries := logs.FilterMessage("upstream request failed").All()
	if len(entries) != 1 {
		t.Fatalf("expected 1 upstream error log, got %v", entries)
	}
	fields := entries[0].ContextMap()
	if fields["provider"] != "demo" || fields["request_id"] != "req-proxy-test" {
		t.Fatalf("unexpected proxy error log fields: %v", fields)
	}
}
