// router_test.go 验证网关路由、跨域、日志、异常恢复及 JSON 和 SSE 转发。

package router

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	"github.com/coustea/ModelGate/internal/config"
	"github.com/coustea/ModelGate/internal/middleware"
	"github.com/coustea/ModelGate/internal/proxy"
	"github.com/coustea/ModelGate/internal/redistest"
	"github.com/coustea/ModelGate/internal/response"
	"github.com/coustea/ModelGate/internal/service"
	"github.com/gin-gonic/gin"
	"go.uber.org/zap"
	"go.uber.org/zap/zaptest/observer"
)

const (
	testAPIKey   = "sk-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
	testAdminKey = "router-admin-key"
	testSecret   = "test-generation-secret"
	currentKey   = "apikey:current"
)

// newTestEngine 用密钥存储替身控制读写结果，限流脚本在独立的测试 Redis 上运行。
func newTestEngine(t *testing.T, store *redistest.Store, proxies map[string]http.Handler, log *zap.Logger) *gin.Engine {
	t.Helper()
	keys, err := service.NewAPIKeyService(store.Client(t), testSecret, log)
	if err != nil {
		t.Fatal(err)
	}
	rateLimit := middleware.RateLimit(redisClient(t, miniredis.RunT(t)), 60, time.Minute, log)
	return New(keys, testAdminKey, rateLimit, proxies, log)
}

// testRouter 为转发测试预置有效凭据和本地上游。
func testRouter(t *testing.T, baseURL string, log *zap.Logger) *gin.Engine {
	t.Helper()
	proxies, err := proxy.NewHandlers(map[string]config.Provider{
		"test": {BaseURL: baseURL, APIKey: "upstream-secret"},
	}, log)
	if err != nil {
		t.Fatal(err)
	}
	store := &redistest.Store{Data: map[string]string{currentKey: testAPIKey}}
	return newTestEngine(t, store, proxies, log)
}

// TestRoutes 验证健康检查、供应商参数错误及已移除路由的状态码和响应体。
func TestRoutes(t *testing.T) {
	// 使用不可达上游，确认这些本地路由和参数校验分支无需访问供应商。
	engine := testRouter(t, "http://127.0.0.1:1/v1", zap.NewNop())
	for _, tc := range []struct {
		name, method, path, provider, body string
		status                             int
	}{
		{"health", "GET", "/health", "", `{"code":0,"message":"ok","data":{"status":"ok"}}`, 200},
		{"missing provider", "POST", "/v1/chat/completions", "", `{"error":{"message":"X-Provider header is required","type":"invalid_request_error"}}`, 400},
		{"unknown provider", "POST", "/v1/chat/completions", "unknown", `{"error":{"message":"provider not found","type":"invalid_request_error"}}`, 404},
		{"old provider route removed", "POST", "/providers/test/v1/chat/completions", "test", `{"code":404,"message":"route not found","data":null}`, 404},
	} {
		t.Run(tc.name, func(t *testing.T) {
			req := httptest.NewRequestWithContext(t.Context(), tc.method, tc.path, nil)
			req.Header.Set("X-Provider", tc.provider)
			if tc.path == "/v1/chat/completions" {
				req.Header.Set("Authorization", "Bearer "+testAPIKey)
			}
			rec := httptest.NewRecorder()
			engine.ServeHTTP(rec, req)
			if rec.Result().Header.Get("Access-Control-Allow-Origin") != "" {
				t.Fatal("unexpected CORS header on request without Origin")
			}
			if rec.Code != tc.status || rec.Body.String() != tc.body {
				t.Fatalf("got %d %s; want %d %s", rec.Code, rec.Body.String(), tc.status, tc.body)
			}
		})
	}
}

// TestLoggerIsolation 验证不同路由实例只使用各自注入的 Zap。
func TestLoggerIsolation(t *testing.T) {
	firstCore, firstLogs := observer.New(zap.InfoLevel)
	secondCore, secondLogs := observer.New(zap.InfoLevel)
	first := newTestEngine(t, &redistest.Store{}, nil, zap.New(firstCore))
	second := newTestEngine(t, &redistest.Store{}, nil, zap.New(secondCore))

	first.ServeHTTP(httptest.NewRecorder(), httptest.NewRequest(http.MethodGet, "/health", nil))
	second.ServeHTTP(httptest.NewRecorder(), httptest.NewRequest(http.MethodGet, "/missing", nil))

	firstAccess := firstLogs.FilterMessage("http request").All()
	secondAccess := secondLogs.FilterMessage("http request").All()
	if len(firstAccess) != 1 || firstAccess[0].ContextMap()["path"] != "/health" ||
		len(secondAccess) != 1 || secondAccess[0].ContextMap()["path"] != "/missing" {
		t.Fatalf("unexpected access logs: first=%v second=%v", firstAccess, secondAccess)
	}
}

// TestCORSPreflight 验证浏览器预检不需要密钥，也不会触发业务处理。
func TestCORSPreflight(t *testing.T) {
	store := &redistest.Store{}
	core, logs := observer.New(zap.InfoLevel)
	engine := newTestEngine(t, store, nil, zap.New(core))

	req := httptest.NewRequest(http.MethodOptions, "/v1/chat/completions", nil)
	req.Header.Set("Origin", "https://agent.example")
	req.Header.Set("Access-Control-Request-Method", "POST")
	req.Header.Set("Access-Control-Request-Headers", "authorization,content-type,x-provider")
	rec := httptest.NewRecorder()
	engine.ServeHTTP(rec, req)

	h := rec.Result().Header
	if rec.Code != http.StatusNoContent || rec.Body.Len() != 0 || store.Gets+store.Sets != 0 {
		t.Fatalf("unexpected preflight response: %d %s, Redis calls: %d", rec.Code, rec.Body, store.Gets+store.Sets)
	}
	if h.Get("Access-Control-Allow-Origin") != "*" || h.Get("Access-Control-Allow-Credentials") != "" {
		t.Fatalf("unexpected origin or credentials policy: %v", h)
	}
	methods := strings.Split(h.Get("Access-Control-Allow-Methods"), ",")
	slices.Sort(methods)
	if !slices.Equal(methods, []string{"GET", "OPTIONS", "POST"}) {
		t.Fatalf("unexpected methods: %v", methods)
	}
	allowed := strings.Split(strings.ToLower(h.Get("Access-Control-Allow-Headers")), ",")
	for _, name := range []string{"authorization", "content-type", "x-provider"} {
		if !slices.Contains(allowed, name) {
			t.Errorf("missing %s in allowed headers: %v", name, allowed)
		}
	}
	// 预检提前结束也只能有一条访问日志，且必须记录最终状态。
	entries := logs.FilterMessage("http request").All()
	id := h.Get("X-Request-ID")
	if id == "" || len(entries) != 1 || entries[0].ContextMap()["request_id"] != id || entries[0].ContextMap()["status"] != int64(rec.Code) {
		t.Fatalf("unexpected preflight access log: %v", entries)
	}
}

// TestCORSRequests 验证跨域只影响浏览器读取响应的权限，实际请求仍按路由认证。
func TestCORSRequests(t *testing.T) {
	engine := testRouter(t, "http://127.0.0.1:1", zap.NewNop())
	for _, tc := range []struct {
		method, path string
		status       int
	}{
		{"GET", "/public/api-key", 200},
		{"POST", "/admin/api-keys", 401},
		{"POST", "/v1/chat/completions", 401},
		{"GET", "/missing", 404},
	} {
		t.Run(tc.path, func(t *testing.T) {
			req := httptest.NewRequest(tc.method, tc.path, nil)
			req.Header.Set("Origin", "https://agent.example")
			rec := httptest.NewRecorder()
			engine.ServeHTTP(rec, req)
			h := rec.Result().Header
			if rec.Code != tc.status || h.Get("Access-Control-Allow-Origin") != "*" ||
				!strings.EqualFold(h.Get("Access-Control-Expose-Headers"), "X-Request-ID,Retry-After") {
				t.Fatalf("unexpected cross-origin response: %d %v", rec.Code, h)
			}
		})
	}
}

// TestForwarding 验证请求路径、查询参数、认证隔离、响应透传和日志请求 ID 的一致性。
func TestForwarding(t *testing.T) {
	const payload = `{"model":"test-model","messages":[{"role":"user","content":"hello"}]}`
	// 成功、限流和上游错误都应原样透传，不能被代理转换成统一的网关错误。
	for _, status := range []int{200, 429, 500} {
		t.Run(http.StatusText(status), func(t *testing.T) {
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				body, err := io.ReadAll(r.Body)
				if err != nil {
					t.Error(err)
				}
				// 重复参数和转义字符用于验证改写目标路径时没有改变合法查询参数。
				if r.Method != "POST" || r.URL.Path != "/handler/v1/chat/completions" || r.URL.RawQuery != "tag=a&tag=b&value=x%2By" {
					t.Errorf("unexpected upstream request: %s %s", r.Method, r.URL)
				}
				if string(body) != payload {
					t.Errorf("request body changed: %s", body)
				}
				if r.Header.Get("Authorization") != "Bearer upstream-secret" {
					t.Error("upstream authorization was not replaced")
				}
				// 在上游实际收到的请求中检查头部，确保客户端敏感信息没有泄漏。
				for _, name := range []string{"X-Provider", "Cookie", "X-Api-Key", "Proxy-Authorization", "X-Forwarded-For"} {
					if r.Header.Get(name) != "" {
						t.Errorf("client header leaked: %s", name)
					}
				}
				if r.Header.Get("Content-Type") != "application/json" || r.Header.Get("Accept") != "application/json, text/event-stream" {
					t.Errorf("unexpected upstream content headers: %v", r.Header)
				}
				w.Header().Set("Content-Type", "application/json")
				w.Header().Set("X-Upstream", "preserved")
				// 供应商的请求 ID 和跨域策略不能覆盖网关的响应头。
				w.Header().Set("X-Request-ID", "upstream-id")
				w.Header().Set("Access-Control-Allow-Origin", "https://upstream.example")
				w.Header().Set("Access-Control-Allow-Credentials", "true")
				w.Header().Set("Access-Control-Expose-Headers", "X-Upstream")
				w.WriteHeader(status)
				_, _ = io.WriteString(w, `{"result":"unchanged"}`)
			}))
			defer upstream.Close()

			// 内存日志观察器用于核对访问日志和请求日志，无需读取实际日志文件。
			core, logs := observer.New(zap.DebugLevel)
			engine := testRouter(t, upstream.URL+"/handler/v1/", zap.New(core))
			req := httptest.NewRequestWithContext(t.Context(), "POST", "/v1/chat/completions?tag=a&tag=b&value=x%2By", strings.NewReader(payload))
			req.Header.Set("X-Provider", " test ")
			req.Header.Set("Origin", "https://agent.example")
			// 主动注入客户端认证和代理头，让上游的头部隔离断言覆盖真实输入。
			for _, name := range []string{"Authorization", "Cookie", "X-Api-Key", "Proxy-Authorization", "X-Forwarded-For"} {
				req.Header.Set(name, "client-secret")
			}
			req.Header.Set("Authorization", "Bearer "+testAPIKey)
			rec := httptest.NewRecorder()
			engine.ServeHTTP(rec, req)
			if rec.Code != status || rec.Body.String() != `{"result":"unchanged"}` || rec.Header().Get("X-Upstream") != "preserved" {
				t.Fatalf("upstream response changed: %d %v %s; logs: %v", rec.Code, rec.Header(), rec.Body.String(), logs.All())
			}
			h := rec.Result().Header
			if !slices.Equal(h.Values("Access-Control-Allow-Origin"), []string{"*"}) ||
				h.Get("Access-Control-Allow-Credentials") != "" || len(h.Values("Access-Control-Expose-Headers")) != 1 {
				t.Fatalf("upstream CORS headers leaked: %v", h)
			}
			entries := logs.FilterMessage("http request").All()
			if len(entries) != 1 || entries[0].ContextMap()["status"] != int64(status) {
				t.Fatalf("missing Zap access log for status %d: %v", status, entries)
			}
			// 网关 ID 必须唯一地出现在响应头，并与转发日志和访问日志中的 ID 一致。
			id := rec.Header().Get("X-Request-ID")
			if id == "" || id == "upstream-id" || len(rec.Header().Values("X-Request-ID")) != 1 {
				t.Fatalf("invalid gateway request ID: %v", rec.Header().Values("X-Request-ID"))
			}
			if entries[0].ContextMap()["provider"] != "test" || entries[0].ContextMap()["response_interrupted"] != false {
				t.Fatalf("unexpected access fields: %v", entries[0].ContextMap())
			}
			for _, entry := range logs.FilterMessage("relay request").All() {
				if entry.ContextMap()["request_id"] != id {
					t.Fatalf("relay request ID differs from response: %v", entry.ContextMap())
				}
			}
			if entries[0].ContextMap()["request_id"] != id {
				t.Fatalf("access request ID differs from response: %v", entries[0].ContextMap())
			}
		})
	}
}

// TestUpstreamConnectionFailure 验证上游连接失败时返回 502，并记录带请求 ID 的错误日志。
func TestUpstreamConnectionFailure(t *testing.T) {
	upstream := httptest.NewServer(http.NotFoundHandler())
	// 保留测试服务器地址但立即关闭监听，稳定触发连接失败而不是上游 HTTP 错误。
	upstream.Close()
	core, logs := observer.New(zap.DebugLevel)
	engine := testRouter(t, upstream.URL, zap.New(core))
	req := httptest.NewRequestWithContext(t.Context(), "POST", "/v1/chat/completions", strings.NewReader(`{}`))
	req.Header.Set("X-Provider", "test")
	req.Header.Set("Authorization", "Bearer "+testAPIKey)
	rec := httptest.NewRecorder()
	engine.ServeHTTP(rec, req)
	const want = `{"error":{"message":"upstream request failed","type":"upstream_error"}}`
	if rec.Code != http.StatusBadGateway || rec.Body.String() != want {
		t.Fatalf("unexpected gateway error: %d %s", rec.Code, rec.Body.String())
	}
	if contentType := rec.Header().Get("Content-Type"); contentType != "application/json; charset=utf-8" {
		t.Fatalf("unexpected gateway error content type: %q", contentType)
	}
	// 连接失败既要返回 502，也要留下带供应商名称和请求 ID 的错误日志。
	entries := logs.FilterMessage("upstream request failed").All()
	if len(entries) != 1 || entries[0].Level != zap.ErrorLevel || entries[0].ContextMap()["provider"] != "test" {
		t.Fatalf("missing Zap upstream error: %v", entries)
	}
	id := rec.Header().Get("X-Request-ID")
	if id == "" || entries[0].ContextMap()["request_id"] != id {
		t.Fatalf("upstream error is missing request ID %q: %v", id, entries)
	}
}

// TestSSEFlushesBeforeUpstreamCompletes 验证上游尚未完成时客户端已能收到首个 SSE 事件。
func TestSSEFlushesBeforeUpstreamCompletes(t *testing.T) {
	const first = "event: token\nid: 1\ndata: {\"text\":\"hello\"}\n\n"
	const last = "data: [DONE]\n\n"
	// 用通道暂停上游的结束事件，客户端必须先收到首个事件才能允许上游完成。
	release := make(chan struct{})
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream; charset=utf-8")
		_, _ = io.WriteString(w, first)
		w.(http.Flusher).Flush()
		// 等待客户端验证首个事件；若测试超时或取消，则退出处理器以便关闭服务器。
		select {
		case <-release:
			_, _ = io.WriteString(w, last)
		case <-r.Context().Done():
		}
	}))
	t.Cleanup(upstream.Close)
	gateway := httptest.NewServer(testRouter(t, upstream.URL+"/v1", zap.NewNop()))
	t.Cleanup(gateway.Close)
	t.Cleanup(cancel)
	req, err := http.NewRequestWithContext(ctx, "POST", gateway.URL+"/v1/chat/completions", strings.NewReader(`{"stream":true}`))
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("X-Provider", "test")
	req.Header.Set("Authorization", "Bearer "+testAPIKey)
	resp, err := gateway.Client().Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		body, _ := io.ReadAll(resp.Body)
		t.Fatalf("unexpected SSE status: %d %s", resp.StatusCode, body)
	}
	if resp.Header.Get("X-Accel-Buffering") != "no" {
		t.Fatal("SSE buffering was not disabled")
	}
	// 在释放上游前读取完整首事件，若代理缓冲到响应结束，这里会因超时而失败。
	buf := make([]byte, len(first))
	if _, err := io.ReadFull(resp.Body, buf); err != nil {
		t.Fatalf("first event was buffered until upstream completed: %v", err)
	}
	if string(buf) != first {
		t.Fatalf("SSE event changed: %q", buf)
	}
	// 首事件已到达客户端后再释放结束事件，继续验证整个流内容保持不变。
	close(release)
	rest, err := io.ReadAll(resp.Body)
	if err != nil || string(rest) != last {
		t.Fatalf("SSE ending changed: %q, %v", rest, err)
	}
}

// TestClientDisconnectCancelsUpstream 验证客户端停止读取后，对应上游请求会被取消。
func TestClientDisconnectCancelsUpstream(t *testing.T) {
	// 上游通过关闭通道通知测试：网关确实把下游断开传递成了上游请求取消。
	canceled := make(chan struct{})
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = io.WriteString(w, "data: ready\n\n")
		w.(http.Flusher).Flush()
		// 首事件写出后保持请求存活，等待网关取消当前上游请求。
		<-r.Context().Done()
		close(canceled)
	}))
	t.Cleanup(upstream.Close)
	core, logs := observer.New(zap.DebugLevel)
	gateway := httptest.NewServer(testRouter(t, upstream.URL, zap.New(core)))
	t.Cleanup(gateway.Close)
	t.Cleanup(cancel)
	req, err := http.NewRequestWithContext(ctx, "POST", gateway.URL+"/v1/chat/completions", strings.NewReader(`{"stream":true}`))
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("X-Provider", "test")
	req.Header.Set("Authorization", "Bearer "+testAPIKey)
	resp, err := gateway.Client().Do(req)
	if err != nil {
		t.Fatal(err)
	}
	if resp.StatusCode != http.StatusOK {
		body, _ := io.ReadAll(resp.Body)
		_ = resp.Body.Close()
		t.Fatalf("unexpected SSE status: %d %s; logs: %v", resp.StatusCode, body, logs.All())
	}
	buf := make([]byte, len("data: ready\n\n"))
	if _, err := io.ReadFull(resp.Body, buf); err != nil {
		_ = resp.Body.Close()
		t.Fatal(err)
	}
	// 在响应尚未结束时关闭客户端响应体，模拟调用方主动中断流式读取。
	_ = resp.Body.Close()
	select {
	case <-canceled:
	case <-ctx.Done():
		t.Fatal("client disconnect did not cancel upstream")
	}
}

// TestRecovery 验证响应写出前后的 panic 处理，以及堆栈日志和访问日志之间的关联。
func TestRecovery(t *testing.T) {
	// 分别制造响应写出前和写出后的 panic，验证可返回 500 与只能停止处理两种分支。
	for _, written := range []bool{false, true} {
		name := "before response"
		if written {
			name = "after response"
		}
		t.Run(name, func(t *testing.T) {
			core, logs := observer.New(zap.DebugLevel)
			engine := testRouter(t, "http://127.0.0.1:1", zap.New(core))
			engine.GET("/panic", func(c *gin.Context) {
				if written {
					c.String(200, "partial")
				}
				panic("test panic")
			})
			rec := httptest.NewRecorder()
			req := httptest.NewRequest(http.MethodGet, "/panic", nil)
			req.Header.Set("Origin", "https://agent.example")
			engine.ServeHTTP(rec, req)
			if rec.Result().Header.Get("Access-Control-Allow-Origin") != "*" {
				t.Fatal("missing CORS header after panic")
			}
			if written {
				if rec.Code != 200 || rec.Body.String() != "partial" {
					t.Fatalf("recovery appended to a written response: %d %s", rec.Code, rec.Body.String())
				}
			} else if rec.Code != 500 || rec.Body.String() != `{"code":500,"message":"internal server error","data":null}` {
				t.Fatalf("unexpected panic response: %d %s", rec.Code, rec.Body.String())
			}
			// 除响应内容外，还验证堆栈、请求 ID 和访问日志中的中断标记。
			entries := logs.FilterMessage("panic recovered").All()
			if len(entries) != 1 || entries[0].Level != zap.ErrorLevel || entries[0].ContextMap()["stack"] == "" {
				t.Fatalf("missing Zap panic log: %v", entries)
			}
			id := rec.Header().Get("X-Request-ID")
			access := logs.FilterMessage("http request").All()
			if id == "" || entries[0].ContextMap()["request_id"] != id || len(access) != 1 || access[0].ContextMap()["request_id"] != id {
				t.Fatalf("panic and access logs must share request ID %q: %v", id, logs.All())
			}
			if access[0].ContextMap()["status"] != int64(rec.Code) || access[0].ContextMap()["response_interrupted"] != written {
				t.Fatalf("unexpected panic access log: %v", access[0].ContextMap())
			}
		})
	}
}

func TestRecoveryUsesRouteErrorFormat(t *testing.T) {
	engine := testRouter(t, "http://127.0.0.1:1", zap.NewNop())
	engine.GET("/panic", response.UseOpenAIErrors, func(*gin.Context) {
		panic("test panic")
	})
	rec := httptest.NewRecorder()
	engine.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/panic", nil))

	const want = `{"error":{"message":"internal server error","type":"internal_error"}}`
	if rec.Code != http.StatusInternalServerError || rec.Body.String() != want {
		t.Fatalf("got %d %s, want 500 %s", rec.Code, rec.Body.String(), want)
	}
}

// TestSSEInterruptionAbortsResponse 验证 HTTP/1.1 和 HTTP/2 下截断的 SSE 响应都会产生读取错误。
func TestSSEInterruptionAbortsResponse(t *testing.T) {
	const partial = "data: partial\n\n"
	// HTTP/1.1 需要中止连接，HTTP/2 需要中止对应流，两种协议都必须让客户端读到错误。
	for _, http2 := range []bool{false, true} {
		name := "HTTP1"
		if http2 {
			name = "HTTP2"
		}
		t.Run(name, func(t *testing.T) {
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "text/event-stream")
				_, _ = io.WriteString(w, partial)
				w.(http.Flusher).Flush()
				// 首段数据已经刷新后强制中止上游，模拟生成过程中连接意外断开的场景。
				panic(http.ErrAbortHandler)
			}))
			t.Cleanup(upstream.Close)
			core, logs := observer.New(zap.DebugLevel)
			// 使用真实 HTTP 服务触发代理的中断行为，ResponseRecorder 无法验证连接或流关闭。
			gateway := httptest.NewUnstartedServer(testRouter(t, upstream.URL, zap.New(core)))
			gateway.EnableHTTP2 = http2
			gateway.StartTLS()
			t.Cleanup(gateway.Close)
			client := gateway.Client()
			client.Timeout = 5 * time.Second
			req, err := http.NewRequestWithContext(t.Context(), "POST", gateway.URL+"/v1/chat/completions", strings.NewReader(`{"stream":true}`))
			if err != nil {
				t.Fatal(err)
			}
			req.Header.Set("X-Provider", "test")
			req.Header.Set("Authorization", "Bearer "+testAPIKey)
			resp, err := client.Do(req)
			if err != nil {
				t.Fatal(err)
			}
			defer resp.Body.Close()
			// 已发送的 200 和部分事件仍会被读取，但后续读取必须报错，不能表现为正常 EOF。
			body, readErr := io.ReadAll(resp.Body)
			if resp.StatusCode != 200 || string(body) != partial || readErr == nil {
				t.Fatalf("truncated SSE must fail: status=%d body=%q error=%v", resp.StatusCode, body, readErr)
			}
			if http2 && resp.ProtoMajor != 2 {
				t.Fatalf("expected HTTP/2, got %s", resp.Proto)
			}
			entries := logs.FilterMessage("http request").All()
			if len(entries) != 1 || entries[0].ContextMap()["response_interrupted"] != true || entries[0].ContextMap()["request_id"] != resp.Header.Get("X-Request-ID") {
				t.Fatalf("missing interrupted access log: %v", entries)
			}
			// 代理中断走标准库的连接终止流程，不应额外记录成普通业务 panic。
			if logs.FilterMessage("panic recovered").Len() != 0 {
				t.Fatal("proxy interruption was logged as an application panic")
			}
		})
	}
}

// TestGenerateAPIKeyRoute 验证 POST /admin/api-keys 的正常签发、参数校验、错误映射及 request_id 传递。
func TestGenerateAPIKeyRoute(t *testing.T) {
	type apiKeyResponse struct {
		Code    *int           `json:"code"`
		Message string         `json:"message"`
		Data    map[string]any `json:"data"`
	}

	t.Run("default empty body", func(t *testing.T) {
		store := &redistest.Store{}
		core, logs := observer.New(zap.DebugLevel)
		log := zap.New(core)
		engine := newTestEngine(t, store, nil, log)

		req := httptest.NewRequestWithContext(t.Context(), http.MethodPost, "/admin/api-keys", nil)
		req.Header.Set("Authorization", "Bearer "+testAdminKey)
		rec := httptest.NewRecorder()
		engine.ServeHTTP(rec, req)

		if rec.Code != http.StatusCreated {
			t.Fatalf("got status %d %s, want 201", rec.Code, rec.Body.String())
		}
		var resp apiKeyResponse
		if err := json.Unmarshal(rec.Body.Bytes(), &resp); err != nil {
			t.Fatal(err)
		}
		if resp.Code == nil || *resp.Code != 0 || resp.Message != "ok" {
			t.Fatalf("unexpected success response: %v", resp)
		}
		apiKey, _ := resp.Data["api_key"].(string)
		if !strings.HasPrefix(apiKey, "sk-") || resp.Data["expires_in_seconds"] != float64(0) {
			t.Fatalf("unexpected response: %v", resp)
		}
		if _, hasExpiresAt := resp.Data["expires_at"]; hasExpiresAt {
			t.Fatalf("expires_at should be omitted when never expires: %v", resp)
		}
		if store.Sets != 1 || store.Data[currentKey] != apiKey || store.TTL != 0 {
			t.Fatalf("unexpected redis write: count=%d ttl=%v", store.Sets, store.TTL)
		}
		id := rec.Header().Get("X-Request-ID")
		genLogs := logs.FilterMessage("api key generated").All()
		if id == "" || len(genLogs) != 1 || genLogs[0].ContextMap()["request_id"] != id {
			t.Fatalf("request_id not propagated to service: header=%q logs=%v", id, genLogs)
		}
		if logs.FilterMessage("http request").Len() != 1 {
			t.Fatalf("missing access log: %v", logs.All())
		}
	})

	t.Run("custom expiration", func(t *testing.T) {
		store := &redistest.Store{}
		engine := newTestEngine(t, store, nil, zap.NewNop())

		req := httptest.NewRequestWithContext(t.Context(), http.MethodPost, "/admin/api-keys", strings.NewReader(`{"expires_in_seconds":3600}`))
		req.Header.Set("Authorization", "Bearer "+testAdminKey)
		req.Header.Set("Content-Type", "application/json")
		rec := httptest.NewRecorder()
		engine.ServeHTTP(rec, req)

		if rec.Code != http.StatusCreated {
			t.Fatalf("got status %d %s, want 201", rec.Code, rec.Body.String())
		}
		if store.TTL != time.Hour {
			t.Fatalf("got expiration %v, want 1h", store.TTL)
		}
		var resp apiKeyResponse
		if err := json.Unmarshal(rec.Body.Bytes(), &resp); err != nil {
			t.Fatal(err)
		}
		if resp.Data["expires_at"] == nil {
			t.Fatalf("expected expires_at in response: %v", resp)
		}
	})

	t.Run("invalid request", func(t *testing.T) {
		store := &redistest.Store{}
		engine := newTestEngine(t, store, nil, zap.NewNop())

		for _, tc := range []struct{ name, body, message string }{
			{"malformed json", `{bad`, "invalid request body"},
			{"negative expiration", `{"expires_in_seconds":-10}`, "expires_in_seconds must be a valid non-negative integer"},
			{"overflowing expiration", `{"expires_in_seconds":9223372037}`, "expires_in_seconds must be a valid non-negative integer"},
		} {
			t.Run(tc.name, func(t *testing.T) {
				req := httptest.NewRequestWithContext(t.Context(), http.MethodPost, "/admin/api-keys", strings.NewReader(tc.body))
				req.Header.Set("Authorization", "Bearer "+testAdminKey)
				req.Header.Set("Content-Type", "application/json")
				rec := httptest.NewRecorder()
				engine.ServeHTTP(rec, req)
				want := `{"code":400,"message":"` + tc.message + `","data":null}`
				if rec.Code != http.StatusBadRequest || rec.Body.String() != want {
					t.Fatalf("got %d %s, want 400 %s", rec.Code, rec.Body.String(), want)
				}
			})
		}
	})

	t.Run("service failure returns 500 with error log", func(t *testing.T) {
		store := &redistest.Store{SetErr: errors.New("redis unavailable")}
		core, logs := observer.New(zap.DebugLevel)
		log := zap.New(core)
		engine := newTestEngine(t, store, nil, log)

		req := httptest.NewRequestWithContext(t.Context(), http.MethodPost, "/admin/api-keys", nil)
		req.Header.Set("Authorization", "Bearer "+testAdminKey)
		rec := httptest.NewRecorder()
		engine.ServeHTTP(rec, req)

		if rec.Code != http.StatusInternalServerError || rec.Body.String() != `{"code":500,"message":"failed to generate api key","data":null}` {
			t.Fatalf("got %d %s, want 500 with the API key error message", rec.Code, rec.Body.String())
		}
		entries := logs.FilterMessage("generate api key failed").All()
		if len(entries) != 1 || entries[0].ContextMap()["request_id"] != rec.Header().Get("X-Request-ID") {
			t.Fatalf("missing correlated error log: %v", entries)
		}
	})
}

// TestRouteAuthentication 验证公开接口绕过认证，受保护接口在失败时终止处理。
func TestRouteAuthentication(t *testing.T) {
	for _, tc := range []struct {
		name, path, authorization string
		missingKey                bool
		getErr                    error
		status, getCalls          int
	}{
		{name: "public without credentials", path: "/health", status: 200},
		{name: "public ignores invalid credentials", path: "/health", authorization: "invalid", getErr: errors.New("redis unavailable"), status: 200},
		{name: "chat requires credentials", path: "/v1/chat/completions", status: 401},
		{name: "key generation requires credentials", path: "/admin/api-keys", status: 401},
		{name: "missing token", path: "/v1/chat/completions", authorization: "Bearer", status: 401},
		{name: "wrong scheme", path: "/v1/chat/completions", authorization: "Basic " + testAPIKey, status: 401},
		{name: "extra token", path: "/v1/chat/completions", authorization: "Bearer " + testAPIKey + " extra", status: 401},
		{name: "invalid key format", path: "/v1/chat/completions", authorization: "Bearer invalid", status: 401},
		{name: "wrong key", path: "/v1/chat/completions", authorization: "Bearer sk-wrong", status: 401, getCalls: 1},
		{name: "missing or expired key", path: "/v1/chat/completions", authorization: "Bearer " + testAPIKey, missingKey: true, status: 401, getCalls: 1},
		{name: "redis failure", path: "/v1/chat/completions", authorization: "Bearer " + testAPIKey, getErr: errors.New("redis unavailable"), status: 500, getCalls: 1},
		{name: "key generation rejects wrong key", path: "/admin/api-keys", authorization: "Bearer sk-wrong", status: 401},
		{name: "valid key reaches chat handler", path: "/v1/chat/completions", authorization: "Bearer " + testAPIKey, status: 400, getCalls: 1},
		{name: "case insensitive scheme", path: "/v1/chat/completions", authorization: "  bEaReR  " + testAPIKey + "  ", status: 400, getCalls: 1},
		{name: "shared key cannot generate", path: "/admin/api-keys", authorization: "Bearer " + testAPIKey, status: 401},
		{name: "admin can initialize missing key", path: "/admin/api-keys", authorization: "Bearer " + testAdminKey, missingKey: true, status: 201},
		{name: "admin allows generation without auth Redis read", path: "/admin/api-keys", authorization: "Bearer " + testAdminKey, getErr: errors.New("redis read unavailable"), status: 201},
		{name: "admin key cannot call chat", path: "/v1/chat/completions", authorization: "Bearer " + testAdminKey, status: 401},
		{name: "old generation route removed", path: "/v1/api-keys", authorization: "Bearer " + testAPIKey, status: 404},
		{name: "admin rejects malformed header", path: "/admin/api-keys", authorization: "Basic " + testAdminKey, status: 401},
		{name: "public fetch without credentials", path: "/public/api-key", status: 200, getCalls: 1},
		{name: "public fetch ignores credentials", path: "/public/api-key", authorization: "invalid", status: 200, getCalls: 1},
		{name: "public missing or expired key", path: "/public/api-key", missingKey: true, status: 503, getCalls: 1},
		{name: "public Redis error", path: "/public/api-key", getErr: errors.New("redis unavailable"), status: 500, getCalls: 1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			store := &redistest.Store{GetErr: tc.getErr}
			if !tc.missingKey {
				store.Data = map[string]string{currentKey: testAPIKey}
			}
			engine := newTestEngine(t, store, nil, zap.NewNop())
			method := http.MethodPost
			if tc.path == "/health" || tc.path == "/public/api-key" {
				method = http.MethodGet
			}
			req := httptest.NewRequestWithContext(t.Context(), method, tc.path, nil)
			req.Header.Set("Authorization", tc.authorization)
			rec := httptest.NewRecorder()
			engine.ServeHTTP(rec, req)
			if rec.Code != tc.status {
				t.Fatalf("got %d %s, want %d", rec.Code, rec.Body.String(), tc.status)
			}
			if store.Gets != tc.getCalls {
				t.Fatalf("got %d Redis reads, want %d", store.Gets, tc.getCalls)
			}
			if tc.status != http.StatusCreated && store.Sets != 0 {
				t.Fatal("request unexpectedly generated a key")
			}
		})
	}
}

// TestAPIKeyRotation 验证管理员轮换 Key 时保留全局计数和窗口截止时间。
func TestAPIKeyRotation(t *testing.T) {
	server := miniredis.RunT(t)
	if err := server.Set(currentKey, testAPIKey); err != nil {
		t.Fatal(err)
	}
	engine := limitedRouter(t, server, 2, http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusOK)
	}))
	request := func(key string, want int) *httptest.ResponseRecorder {
		t.Helper()
		rec := chatRequest(engine, key, "a", "192.0.2.1:80")
		if rec.Code != want {
			t.Fatalf("got %d %s, want %d", rec.Code, rec.Body.String(), want)
		}
		return rec
	}

	// 先用掉一次额度，再通过管理接口轮换 Key。
	request(testAPIKey, 200)
	server.FastForward(15 * time.Second)
	req := httptest.NewRequestWithContext(t.Context(), http.MethodPost, "/admin/api-keys", nil)
	req.Header.Set("Authorization", "Bearer "+testAdminKey)
	rec := httptest.NewRecorder()
	engine.ServeHTTP(rec, req)
	if rec.Code != http.StatusCreated {
		t.Fatalf("generate failed: %d %s", rec.Code, rec.Body.String())
	}
	var result struct {
		Data struct {
			APIKey string `json:"api_key"`
		} `json:"data"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &result); err != nil {
		t.Fatal(err)
	}

	// 旧 Key 认证失败不计数，新 Key 只能使用本窗口剩余的一次额度。
	request(testAPIKey, 401)
	request(result.Data.APIKey, 200)
	rec = request(result.Data.APIKey, 429)
	if wait := rec.Header().Get("Retry-After"); wait != "45" {
		t.Fatalf("unexpected Retry-After on rotation: got %q, want 45 seconds", wait)
	}

	// 按原窗口截止时间恢复额度，轮换不会重新开始计时。
	server.FastForward(45 * time.Second)
	request(result.Data.APIKey, 200)
}

// TestPublicAPIKeyLifecycle 验证初始化、重复领取、轮换和过期后的公共行为。
func TestPublicAPIKeyLifecycle(t *testing.T) {
	store := &redistest.Store{}
	core, logs := observer.New(zap.DebugLevel)
	log := zap.New(core)
	engine := newTestEngine(t, store, nil, log)
	fetch := func(status int, want string) {
		t.Helper()
		beforeWrites, beforeTTL := store.Sets, store.TTL
		req := httptest.NewRequestWithContext(t.Context(), http.MethodGet, "/public/api-key", nil)
		rec := httptest.NewRecorder()
		engine.ServeHTTP(rec, req)
		if rec.Code != status || rec.Header().Get("Cache-Control") != "no-store" {
			t.Fatalf("unexpected fetch response: %d %v %s", rec.Code, rec.Header(), rec.Body.String())
		}
		var body struct {
			Data *struct {
				APIKey string `json:"api_key"`
			} `json:"data"`
		}
		if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil {
			t.Fatal(err)
		}
		if want != "" && (body.Data == nil || body.Data.APIKey != want) {
			t.Fatal("fetch returned different key")
		}
		if want == "" && body.Data != nil {
			t.Fatal("unavailable key leaked data")
		}
		if store.Sets != beforeWrites || store.TTL != beforeTTL {
			t.Fatal("fetch modified key or TTL")
		}
		if strings.Contains(rec.Body.String(), testAdminKey) || strings.Contains(rec.Body.String(), testSecret) {
			t.Fatal("fetch leaked server credentials")
		}
	}
	generate := func() string {
		t.Helper()
		req := httptest.NewRequestWithContext(t.Context(), http.MethodPost, "/admin/api-keys", strings.NewReader(`{"expires_in_seconds":3600}`))
		req.Header.Set("Authorization", "Bearer "+testAdminKey)
		rec := httptest.NewRecorder()
		engine.ServeHTTP(rec, req)
		if rec.Code != http.StatusCreated || rec.Header().Get("Cache-Control") != "no-store" {
			t.Fatalf("generate failed: %d %s", rec.Code, rec.Body.String())
		}
		if store.TTL != time.Hour {
			t.Fatalf("wrong TTL: %v", store.TTL)
		}
		return store.Data[currentKey]
	}
	fetch(http.StatusServiceUnavailable, "")
	first := generate()
	fetch(http.StatusOK, first)
	fetch(http.StatusOK, first)
	second := generate()
	if first == second {
		t.Fatal("rotation reused old key")
	}
	fetch(http.StatusOK, second)
	// 模拟 Redis TTL 到期后的 GET 未命中，与首次初始化使用同一处理分支。
	delete(store.Data, currentKey)
	fetch(http.StatusServiceUnavailable, "")
	if store.Sets != 2 {
		t.Fatalf("expected only two administrator writes, got %d", store.Sets)
	}
	for _, entry := range logs.All() {
		for _, field := range entry.ContextMap() {
			value, _ := field.(string)
			for _, secret := range []string{first, second, testAdminKey, testSecret} {
				if strings.Contains(value, secret) {
					t.Fatal("credential leaked in log")
				}
			}
		}
	}
}
