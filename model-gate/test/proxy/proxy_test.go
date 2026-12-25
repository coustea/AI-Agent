// proxy_test.go 验证单厂商反向代理构造、固定聊天路径、认证与会话头隔离、错误归一化与 trailer 隔离。
package proxy_test

import (
	"io"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"testing"

	"github.com/coustea/ModelGate/internal/logger"
	"github.com/coustea/ModelGate/internal/proxy"
	"go.uber.org/zap"
	"go.uber.org/zap/zaptest/observer"
)

// TestChatCompletionsURL 验证合法地址可构建代理，缺失主机或非 HTTP 协议地址会被拒绝。
func TestChatCompletionsURL(t *testing.T) {
	transport := proxy.SharedTransport()
	t.Cleanup(transport.CloseIdleConnections)
	for _, tc := range []struct {
		name, baseURL string
		valid         bool
	}{
		{"root", "https://upstream.test", true},
		{"API prefix", "https://upstream.test/api/v1/", true},
		{"missing URL", " ", false},
		{"missing host", "/v1", false},
		{"unsupported scheme", "ftp://upstream.test", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			_, err := proxy.NewProxy(proxy.Config{
				Provider: "demo",
				BaseURL:  tc.baseURL,
			}, transport, zap.NewNop())
			if tc.valid && err != nil {
				t.Fatal(err)
			}
			if !tc.valid && err == nil {
				t.Fatalf("expected %q to be rejected", tc.baseURL)
			}
		})
	}
}

// TestNewProxyRequiresTransport 验证缺少共享传输层时在构造阶段拒绝，不隐式创建独立连接池。
func TestNewProxyRequiresTransport(t *testing.T) {
	_, err := proxy.NewProxy(proxy.Config{BaseURL: "https://upstream.test/v1"}, nil, zap.NewNop())
	if err == nil || !strings.Contains(err.Error(), "transport is required") {
		t.Fatalf("expected transport error, got %v", err)
	}
}

// TestProxyPreservesProviderPathPrefix 验证多级路径前缀会保留到上游固定的 chat/completions。
func TestProxyPreservesProviderPathPrefix(t *testing.T) {
	var gotPath string
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotPath = r.URL.Path
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{}`))
	}))
	defer upstream.Close()

	transport := proxy.SharedTransport()
	t.Cleanup(transport.CloseIdleConnections)

	handler, err := proxy.NewProxy(proxy.Config{
		Provider: "opencode-go",
		BaseURL:  upstream.URL + "/inference/go/openai/v1",
	}, transport, zap.NewNop())
	if err != nil {
		t.Fatal(err)
	}
	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{}`))
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("unexpected proxy status: %d", rec.Code)
	}
	if gotPath != "/inference/go/openai/v1/chat/completions" {
		t.Fatalf("upstream path = %q", gotPath)
	}
}

// TestProxySessionHeaderAndUserAgent 验证会话标识由 Run 派生或随机生成，客户端头不透传。
func TestProxySessionHeaderAndUserAgent(t *testing.T) {
	var received []http.Header
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		received = append(received, r.Header.Clone())
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{}`))
	}))
	defer upstream.Close()

	transport := proxy.SharedTransport()
	t.Cleanup(transport.CloseIdleConnections)

	handler, err := proxy.NewProxy(proxy.Config{
		Provider:      "opencode-go",
		BaseURL:       upstream.URL + "/v1",
		APIKey:        "provider-secret",
		SessionHeader: "x-opencode-session",
	}, transport, zap.NewNop())
	if err != nil {
		t.Fatal(err)
	}

	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{}`))
	req.Header.Set("X-Run-ID", "run-123")
	req.Header.Set("X-Session-ID", "conversation-123")
	req.Header.Set("Content-Encoding", "gzip")
	req.Header.Set("X-Client-Only", "must-not-forward")
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, req)

	randomReq := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{}`))
	randomRec := httptest.NewRecorder()
	handler.ServeHTTP(randomRec, randomReq)

	if rec.Code != http.StatusOK || randomRec.Code != http.StatusOK {
		t.Fatalf("unexpected proxy statuses: %d %d", rec.Code, randomRec.Code)
	}
	first := received[0]
	if got := first.Get("X-Opencode-Session"); got != "run-123" {
		t.Fatalf("upstream session header = %q", got)
	}
	if got := first.Get("User-Agent"); got != "Mentorly/1.0" {
		t.Fatalf("upstream user agent = %q", got)
	}
	for _, name := range []string{"X-Session-ID", "X-Client-Only", "Content-Encoding", "X-Run-ID"} {
		if first.Get(name) != "" {
			t.Fatalf("client header %s leaked upstream: %v", name, first)
		}
	}
	if first.Get("Authorization") != "Bearer provider-secret" {
		t.Fatalf("upstream authorization = %q", first.Get("Authorization"))
	}
	second := received[1]
	if got := second.Get("X-Opencode-Session"); got == "" || got == "conversation-123" || got == "run-123" {
		t.Fatalf("random session header must be generated: %q", got)
	}
}

// TestProxyErrorHandlerLogging 验证反向代理直接使用注入日志器并合并 provider 与 request_id。
func TestProxyErrorHandlerLogging(t *testing.T) {
	upstream := httptest.NewServer(http.NotFoundHandler())
	upstream.Close()

	core, logs := observer.New(zap.DebugLevel)
	transport := proxy.SharedTransport()
	t.Cleanup(transport.CloseIdleConnections)

	handler, err := proxy.NewProxy(proxy.Config{
		Provider: "demo",
		BaseURL:  upstream.URL,
	}, transport, zap.New(core))
	if err != nil {
		t.Fatal(err)
	}

	ctx := logger.WithRequestID(t.Context(), "req-proxy-test")
	req := httptest.NewRequestWithContext(ctx, http.MethodPost, "/v1/chat/completions", strings.NewReader(`{}`))
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, req)

	if rec.Code != http.StatusBadGateway {
		t.Fatalf("got status %d, want 502", rec.Code)
	}
	if want := `{"error":{"message":"upstream request failed","type":"upstream_error"}}`; rec.Body.String() != want {
		t.Fatalf("unexpected proxy error body: %s", rec.Body.String())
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

// TestProxyNormalizesUpstreamErrorResponse 验证上游非 2xx 在代理层被改写为统一错误体和 JSON 头。
func TestProxyNormalizesUpstreamErrorResponse(t *testing.T) {
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.Header().Set("X-Upstream", "must-not-leak")
		w.Header().Set("Trailer", "X-Upstream-Trailer")
		w.WriteHeader(http.StatusTooManyRequests)
		_, _ = w.Write([]byte(`{"message":"slow down"}`))
		w.Header().Set("X-Upstream-Trailer", "must-not-leak")
	}))
	defer upstream.Close()

	transport := proxy.SharedTransport()
	t.Cleanup(transport.CloseIdleConnections)

	handler, err := proxy.NewProxy(proxy.Config{
		Provider: "demo",
		BaseURL:  upstream.URL + "/v1",
	}, transport, zap.NewNop())
	if err != nil {
		t.Fatal(err)
	}

	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{}`))
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, req)

	const want = `{"error":{"message":"slow down","type":"rate_limit_error"}}`
	if rec.Code != http.StatusTooManyRequests || rec.Body.String() != want {
		t.Fatalf("unexpected normalized upstream error: %d %s", rec.Code, rec.Body.String())
	}
	if rec.Header().Get("X-Upstream") != "" {
		t.Fatalf("upstream header leaked: %v", rec.Header())
	}
	if rec.Header().Get("Trailer") != "" || rec.Header().Get("X-Upstream-Trailer") != "" {
		t.Fatalf("upstream error trailer leaked: %v", rec.Header())
	}
	if got := rec.Header().Get("Content-Type"); got != "application/json; charset=utf-8" {
		t.Fatalf("Content-Type = %q", got)
	}
	if got := rec.Header().Get("Content-Length"); got != strconv.Itoa(len(want)) {
		t.Fatalf("Content-Length = %q, want %d", got, len(want))
	}
}

// TestProxyDropsRequestTrailers 验证入站 chunked/trailer 元数据不会覆盖出站头或发给上游。
func TestProxyDropsRequestTrailers(t *testing.T) {
	type observedRequest struct {
		authorization    string
		trailer          http.Header
		transferEncoding []string
		trailerHeader    string
	}
	observed := make(chan observedRequest, 1)
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		observed <- observedRequest{
			authorization:    r.Header.Get("Authorization"),
			trailer:          r.Trailer.Clone(),
			transferEncoding: append([]string(nil), r.TransferEncoding...),
			trailerHeader:    r.Header.Get("Trailer"),
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{}`)
	}))
	defer upstream.Close()

	transport := proxy.SharedTransport()
	t.Cleanup(transport.CloseIdleConnections)

	handler, err := proxy.NewProxy(proxy.Config{
		Provider: "demo",
		BaseURL:  upstream.URL,
		APIKey:   "provider-secret",
	}, transport, zap.NewNop())
	if err != nil {
		t.Fatal(err)
	}

	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{}`))
	req.TransferEncoding = []string{"chunked"}
	req.Trailer = http.Header{
		"Authorization": {"client-trailer-leak"},
		"X-Session-ID":  {"trailer-session-leak"},
	}
	req.Header.Set("Trailer", "Authorization, X-Session-ID")
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("proxy status = %d %s", rec.Code, rec.Body.String())
	}

	got := <-observed
	if got.authorization != "Bearer provider-secret" {
		t.Fatalf("upstream authorization = %q, want provider credential", got.authorization)
	}
	if got.trailerHeader != "" || len(got.trailer) != 0 {
		t.Fatalf("request trailer leaked upstream: header=%q trailer=%v", got.trailerHeader, got.trailer)
	}
	if len(got.transferEncoding) != 0 {
		t.Fatalf("client transfer encoding leaked upstream: %v", got.transferEncoding)
	}
}
