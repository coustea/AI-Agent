// router_test.go 使用模拟上游验证路由、请求转发、日志关联、异常恢复及 SSE 的端到端行为。

package router

import (
	"context"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/coustea/ModelGate/internal/config"
	"github.com/coustea/ModelGate/internal/relay"
	"github.com/gin-gonic/gin"
	"go.uber.org/zap"
	"go.uber.org/zap/zaptest/observer"
)

// testRouter 使用指定上游和日志器构建测试路由，并在测试结束后恢复全局日志器。
func testRouter(t *testing.T, baseURL string, logger *zap.Logger) *gin.Engine {
	t.Helper()
	// ReplaceGlobals 返回恢复函数，将其注册到测试清理阶段，隔离每个测试的全局日志器。
	t.Cleanup(zap.ReplaceGlobals(logger))
	r, err := relay.New(map[string]config.Provider{
		"test": {BaseURL: baseURL, APIKey: "upstream-secret"},
	})
	if err != nil {
		t.Fatal(err)
	}
	return New(r)
}

// TestRoutes 验证健康检查、供应商参数错误及已移除路由的状态码和响应体。
func TestRoutes(t *testing.T) {
	// 使用不可达上游，确认这些本地路由和参数校验分支无需访问供应商。
	engine := testRouter(t, "http://127.0.0.1:1/v1", zap.NewNop())
	for _, tc := range []struct {
		name, method, path, provider, body string
		status                             int
	}{
		{"health", "GET", "/health", "", `{"status":"ok"}`, 200},
		{"missing provider", "POST", "/v1/chat/completions", "", `{"error":{"message":"X-Provider header is required","type":"invalid_request_error"}}`, 400},
		{"unknown provider", "POST", "/v1/chat/completions", "unknown", `{"error":{"message":"provider not found","type":"invalid_request_error"}}`, 404},
		{"old provider route removed", "POST", "/providers/test/v1/chat/completions", "test", "404 page not found", 404},
	} {
		t.Run(tc.name, func(t *testing.T) {
			req := httptest.NewRequestWithContext(t.Context(), tc.method, tc.path, nil)
			req.Header.Set("X-Provider", tc.provider)
			rec := httptest.NewRecorder()
			engine.ServeHTTP(rec, req)
			if rec.Code != tc.status || rec.Body.String() != tc.body {
				t.Fatalf("got %d %s; want %d %s", rec.Code, rec.Body.String(), tc.status, tc.body)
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
				if r.Method != "POST" || r.URL.Path != "/api/v1/chat/completions" || r.URL.RawQuery != "tag=a&tag=b&value=x%2By" {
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
				// 故意返回供应商自己的 ID，检查网关是否仍保留客户端收到的网关 ID。
				w.Header().Set("X-Request-ID", "upstream-id")
				w.WriteHeader(status)
				_, _ = io.WriteString(w, `{"result":"unchanged"}`)
			}))
			defer upstream.Close()

			// 内存日志观察器用于核对访问日志和请求日志，无需读取实际日志文件。
			core, logs := observer.New(zap.DebugLevel)
			engine := testRouter(t, upstream.URL+"/api/v1/", zap.New(core))
			req := httptest.NewRequestWithContext(t.Context(), "POST", "/v1/chat/completions?tag=a&tag=b&value=x%2By", strings.NewReader(payload))
			req.Header.Set("X-Provider", " test ")
			// 主动注入客户端认证和代理头，让上游的头部隔离断言覆盖真实输入。
			for _, name := range []string{"Authorization", "Cookie", "X-Api-Key", "Proxy-Authorization", "X-Forwarded-For"} {
				req.Header.Set(name, "client-secret")
			}
			rec := httptest.NewRecorder()
			engine.ServeHTTP(rec, req)
			if rec.Code != status || rec.Body.String() != `{"result":"unchanged"}` || rec.Header().Get("X-Upstream") != "preserved" {
				t.Fatalf("upstream response changed: %d %v %s; logs: %v", rec.Code, rec.Header(), rec.Body.String(), logs.All())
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
	rec := httptest.NewRecorder()
	engine.ServeHTTP(rec, req)
	if rec.Code != 502 || !strings.Contains(rec.Body.String(), `"type":"upstream_error"`) {
		t.Fatalf("unexpected gateway error: %d %s", rec.Code, rec.Body.String())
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
			engine.ServeHTTP(rec, httptest.NewRequest("GET", "/panic", nil))
			if written {
				if rec.Code != 200 || rec.Body.String() != "partial" {
					t.Fatalf("recovery appended to a written response: %d %s", rec.Code, rec.Body.String())
				}
			} else if rec.Code != 500 || !strings.Contains(rec.Body.String(), `"type":"internal_error"`) {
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
