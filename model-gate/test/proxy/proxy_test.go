// proxy_test.go 验证供应商地址构建、对话接口路径拼接及反向代理行为。

package proxy_test

import (
	"io"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"testing"

	"github.com/coustea/ModelGate/internal/config"
	"github.com/coustea/ModelGate/internal/logger"
	"github.com/coustea/ModelGate/internal/proxy"
	"go.uber.org/zap"
	"go.uber.org/zap/zaptest/observer"
)

// TestChatCompletionsURL 验证合法地址可构建代理，并检查缺失主机或非 HTTP 协议地址会被拒绝。
func TestChatCompletionsURL(t *testing.T) {
	// 表驱动覆盖合法根地址、带路径前缀地址及空值、缺主机、不支持协议等非法 BaseURL。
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
		// 每个子用例独立构建代理，避免共享状态影响地址校验结果。
		t.Run(tc.name, func(t *testing.T) {
			// 构建过程解析 BaseURL 并拼接 chat/completions，以是否报错验证配置边界。
			_, closeProxies, err := proxy.NewHandlers(map[string]config.Provider{
				"demo": {BaseURL: tc.baseURL},
			}, zap.NewNop())
			// 构建成功时释放传输层空闲连接，防止子用例泄漏资源。
			if err == nil {
				closeProxies()
			}
			// 合法地址必须成功，非法地址必须返回错误而不能静默生成坏代理。
			if tc.valid && err != nil {
				t.Fatal(err)
			}
			if !tc.valid && err == nil {
				t.Fatalf("expected %q to be rejected", tc.baseURL)
			}
		})
	}
}

// TestProxyPreservesProviderPathPrefix 验证多级路径前缀会保留到上游对话接口。
func TestProxyPreservesProviderPathPrefix(t *testing.T) {
	// 记录上游实际收到的路径，验证供应商前缀与对话接口路径被正确拼接。
	var gotPath string
	// 假上游仅回显路径并返回空 JSON 成功响应。
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotPath = r.URL.Path
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{}`))
	}))
	defer upstream.Close()

	// 供应商 BaseURL 含多级前缀 /inference/go/openai/v1，代理应保留该前缀。
	proxies, closeProxies, err := proxy.NewHandlers(map[string]config.Provider{
		"opencode-go": {BaseURL: upstream.URL + "/inference/go/openai/v1"},
	}, zap.NewNop())
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(closeProxies)
	// 网关侧请求固定为 /v1/chat/completions，代理应将其替换为供应商完整对话地址。
	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{}`))
	rec := httptest.NewRecorder()
	// 直接调用该供应商代理，避免经过完整服务层而混淆路径改写责任。
	proxies["opencode-go"].ServeHTTP(rec, req)
	// 上游返回 200 应被代理原样透传。
	if rec.Code != http.StatusOK {
		t.Fatalf("unexpected proxy status: %d", rec.Code)
	}
	// 最终路径必须保留多级前缀并追加 /chat/completions，不能只剩网关路由。
	if gotPath != "/inference/go/openai/v1/chat/completions" {
		t.Fatalf("upstream path = %q", gotPath)
	}
}

// TestProxySessionHeaderAndUserAgent 验证会话标识由 Run 派生或随机生成，
// 且客户端 X-Session-ID、其他客户端头或未压缩请求的编码说明不会透传到上游。
func TestProxySessionHeaderAndUserAgent(t *testing.T) {
	// 按顺序保存两次请求的上游头快照，分别验证带 Run ID 与随机会话两种场景。
	var received []http.Header
	// 假上游克隆收到的请求头并返回空 JSON 成功响应。
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		received = append(received, r.Header.Clone())
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{}`))
	}))
	defer upstream.Close()

	// 配置供应商密钥与会话头 x-opencode-session，验证认证和会话标识注入。
	proxies, closeProxies, err := proxy.NewHandlers(map[string]config.Provider{
		"opencode-go": {
			BaseURL: upstream.URL + "/v1", APIKey: "provider-secret",
			SessionHeader: "x-opencode-session",
		},
	}, zap.NewNop())
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(closeProxies)

	// 第一个请求携带 X-Run-ID，同时故意放入应被隔离的客户端头。
	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{}`))
	// Run ID 作为渠道私有会话头来源，但本身不得透传给上游。
	req.Header.Set("X-Run-ID", "run-123")
	// 客户端会话 ID 必须被忽略，不能覆盖由 Run 派生的会话标识。
	req.Header.Set("X-Session-ID", "conversation-123")
	// 即便客户端声明 gzip，出站转发的是未压缩正文，编码说明不得透传。
	req.Header.Set("Content-Encoding", "gzip")
	// 任意客户端私有头不得沿出站头白名单泄漏。
	req.Header.Set("X-Client-Only", "must-not-forward")
	rec := httptest.NewRecorder()
	// 通过真实代理发送第一个请求，触发会话头注入与头隔离逻辑。
	proxies["opencode-go"].ServeHTTP(rec, req)
	// 没有 Run ID 的调用必须生成新的随机会话标识，不能复用某个固定值。
	randomReq := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{}`))
	randomRec := httptest.NewRecorder()
	// 发送无 Run ID 请求，检查生成的会话标识非空且不等于上一请求的客户端 X-Session-ID 或 Run ID。
	proxies["opencode-go"].ServeHTTP(randomRec, randomReq)

	// 两次请求都应返回 200，否则后续头断言没有意义。
	if rec.Code != http.StatusOK || randomRec.Code != http.StatusOK {
		t.Fatalf("unexpected proxy statuses: %d %d", rec.Code, randomRec.Code)
	}
	// 先验证带 Run ID 的上游请求头。
	first := received[0]
	// 会话头应由 X-Run-ID 原样派生为 run-123。
	if got := first.Get("X-Opencode-Session"); got != "run-123" {
		t.Fatalf("upstream session header = %q", got)
	}
	// 固定产品 UA 应替代默认 Go 客户端标识，避免暴露通用 HTTP 库名称。
	if got := first.Get("User-Agent"); got != "Mentorly/1.0" {
		t.Fatalf("upstream user agent = %q", got)
	}
	// 客户端自带会话头、私有头、编码声明与 Run ID 均不得透传给上游。
	for _, name := range []string{"X-Session-ID", "X-Client-Only", "Content-Encoding", "X-Run-ID"} {
		if first.Get(name) != "" {
			t.Fatalf("client header %s leaked upstream: %v", name, first)
		}
	}
	// 上游认证使用供应商配置的密钥。
	if first.Get("Authorization") != "Bearer provider-secret" {
		t.Fatalf("upstream authorization = %q", first.Get("Authorization"))
	}
	// 再验证无 Run ID 请求生成的随机会话头。
	second := received[1]
	// 随机标识必须非空，且不能等于上一请求的客户端 X-Session-ID 或 Run ID。
	if got := second.Get("X-Opencode-Session"); got == "" || got == "conversation-123" || got == "run-123" {
		t.Fatalf("random session header must be generated: %q", got)
	}
}

// TestProxyErrorHandlerLogging 验证反向代理直接使用注入日志器并自动合并 provider 与 request_id。
func TestProxyErrorHandlerLogging(t *testing.T) {
	// 创建后立即关闭假上游，确保代理连接必然失败并进入 ErrorHandler。
	upstream := httptest.NewServer(http.NotFoundHandler())
	upstream.Close()

	// 使用 observer 捕获注入日志器的输出与字段，验证代理确实复用该日志器。
	core, logs := observer.New(zap.DebugLevel)
	// 为已关闭上游构建代理并注入捕获日志器。
	proxies, closeProxies, err := proxy.NewHandlers(map[string]config.Provider{
		"demo": {BaseURL: upstream.URL},
	}, zap.New(core))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(closeProxies)

	// 在请求上下文注入 request_id，验证错误日志自动合并该字段。
	ctx := logger.WithRequestID(t.Context(), "req-proxy-test")
	// 携带该上下文构造聊天请求，确保代理错误回调能读取 request_id。
	req := httptest.NewRequestWithContext(ctx, http.MethodPost, "/v1/chat/completions", strings.NewReader(`{}`))
	rec := httptest.NewRecorder()
	// 上游已关闭，请求应在传输阶段失败并走统一错误处理。
	proxies["demo"].ServeHTTP(rec, req)

	// 传输错误必须映射为 502 Bad Gateway。
	if rec.Code != http.StatusBadGateway {
		t.Fatalf("got status %d, want 502", rec.Code)
	}
	// 错误体需使用网关统一 upstream_error JSON，不暴露底层网络错误细节。
	if want := `{"error":{"message":"upstream request failed","type":"upstream_error"}}`; rec.Body.String() != want {
		t.Fatalf("unexpected proxy error body: %s", rec.Body.String())
	}
	// 按固定消息过滤日志，确认恰好记录一条上游失败日志。
	entries := logs.FilterMessage("upstream request failed").All()
	if len(entries) != 1 {
		t.Fatalf("expected 1 upstream error log, got %v", entries)
	}
	// 日志上下文应合并 provider=demo 与 request_id=req-proxy-test 两个字段。
	fields := entries[0].ContextMap()
	if fields["provider"] != "demo" || fields["request_id"] != "req-proxy-test" {
		t.Fatalf("unexpected proxy error log fields: %v", fields)
	}
}

// TestProxyNormalizesUpstreamErrorResponse 验证上游非 2xx 在代理层被改写为统一错误体和 JSON 头。
func TestProxyNormalizesUpstreamErrorResponse(t *testing.T) {
	// 假上游返回 429 JSON、私有响应头和 trailer，验证代理归一化并清除泄漏字段。
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		// 上游设置私有头与 Trailer 声明，用于确认响应头会被网关重建而非透传。
		w.Header().Set("Content-Type", "application/json")
		w.Header().Set("X-Upstream", "must-not-leak")
		w.Header().Set("Trailer", "X-Upstream-Trailer")
		// 返回 429 触发非 2xx 归一化分支。
		w.WriteHeader(http.StatusTooManyRequests)
		// 写入错误 message，归一化后应作为 rate_limit_error 的 message。
		_, _ = w.Write([]byte(`{"message":"slow down"}`))
		// 写响应后声明 trailer，收尾时该头不得泄漏给客户端。
		w.Header().Set("X-Upstream-Trailer", "must-not-leak")
	}))
	defer upstream.Close()
	// 配置带 /v1 前缀的供应商，代理应把请求发往 /v1/chat/completions。
	proxies, closeProxies, err := proxy.NewHandlers(map[string]config.Provider{
		"demo": {BaseURL: upstream.URL + "/v1"},
	}, zap.NewNop())
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(closeProxies)

	// 构造聊天请求并由代理转发到返回 429 的假上游。
	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{}`))
	rec := httptest.NewRecorder()
	// 执行代理，触发上游错误归一化和响应头重建。
	proxies["demo"].ServeHTTP(rec, req)

	// 429 映射为统一 rate_limit_error JSON，正文只保留上游 message。
	const want = `{"error":{"message":"slow down","type":"rate_limit_error"}}`
	// 状态码需保留 429，错误体需匹配统一格式。
	if rec.Code != http.StatusTooManyRequests || rec.Body.String() != want {
		t.Fatalf("unexpected normalized upstream error: %d %s", rec.Code, rec.Body.String())
	}
	// 上游私有头不得出现在客户端响应。
	if rec.Header().Get("X-Upstream") != "" {
		t.Fatalf("upstream header leaked: %v", rec.Header())
	}
	// Trailer 声明与上游 trailer 都不得泄漏。
	if rec.Header().Get("Trailer") != "" || rec.Header().Get("X-Upstream-Trailer") != "" {
		t.Fatalf("upstream error trailer leaked: %v", rec.Header())
	}
	// 归一化错误体固定输出 JSON 内容类型。
	if got := rec.Header().Get("Content-Type"); got != "application/json; charset=utf-8" {
		t.Fatalf("Content-Type = %q", got)
	}
	// Content-Length 必须与实际错误体字节数一致，避免分帧或长度错乱。
	if got := rec.Header().Get("Content-Length"); got != strconv.Itoa(len(want)) {
		t.Fatalf("Content-Length = %q, want %d", got, len(want))
	}
}

// TestProxyDropsRequestTrailers 验证入站 chunked/trailer 元数据不会覆盖出站头或发给上游。
func TestProxyDropsRequestTrailers(t *testing.T) {
	// 记录上游看到的认证头与 chunked/trailer 元数据，用于确认客户端元数据被清除。
	type observedRequest struct {
		authorization    string
		trailer          http.Header
		transferEncoding []string
		trailerHeader    string
	}
	// 带缓冲 channel 接收上游 handler 的观测结果，避免收发顺序阻塞。
	observed := make(chan observedRequest, 1)
	// 假上游读取并丢弃请求体后回传元数据，并返回空 JSON 成功响应。
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		// 消耗完请求体，使 Go 服务器在 handler 返回前完成 trailer 解析。
		_, _ = io.Copy(io.Discard, r.Body)
		// 快照 trailer 与传输编码切片，防止请求回收后数据变化。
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
	// 供应商配置密钥，验证客户端 Authorization trailer 不能覆盖服务端凭据。
	proxies, closeProxies, err := proxy.NewHandlers(map[string]config.Provider{
		"demo": {BaseURL: upstream.URL, APIKey: "provider-secret"},
	}, zap.NewNop())
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(closeProxies)

	// 构造带占位正文的请求，随后手工注入 chunked 与 trailer 元数据。
	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{}`))
	// 声明 chunked 传输编码，模拟流式客户端入站。
	req.TransferEncoding = []string{"chunked"}
	// 注入 Authorization 与 X-Session-ID trailer，模拟试图覆盖认证或伪造会话头的客户端。
	req.Trailer = http.Header{
		"Authorization": {"client-trailer-leak"},
		"X-Session-ID":  {"trailer-session-leak"},
	}
	// 声明 Trailer 头，让标准库按 chunked trailer 语义处理这些字段。
	req.Header.Set("Trailer", "Authorization, X-Session-ID")
	rec := httptest.NewRecorder()
	// 执行代理，验证 rewrite 清除入站 chunked/trailer 并重建出站头。
	proxies["demo"].ServeHTTP(rec, req)
	// 正常请求应返回 200，否则无法确认转发成功。
	if rec.Code != http.StatusOK {
		t.Fatalf("proxy status = %d %s", rec.Code, rec.Body.String())
	}

	// 读取上游对出站请求的观测结果。
	got := <-observed
	// 上游认证必须使用供应商密钥，不能沿用客户端 trailer 中的 Authorization。
	if got.authorization != "Bearer provider-secret" {
		t.Fatalf("upstream authorization = %q, want provider credential", got.authorization)
	}
	// 出站请求不得携带 Trailer 声明或 trailer 值，防止客户端头绕过白名单。
	if got.trailerHeader != "" || len(got.trailer) != 0 {
		t.Fatalf("request trailer leaked upstream: header=%q trailer=%v", got.trailerHeader, got.trailer)
	}
	// 清除客户端 TransferEncoding 后，出站请求应使用显式长度而非 chunked。
	if len(got.transferEncoding) != 0 {
		t.Fatalf("client transfer encoding leaked upstream: %v", got.transferEncoding)
	}
}
