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

func testRouter(t *testing.T, baseURL string, logger *zap.Logger) *gin.Engine {
	t.Helper()
	t.Cleanup(zap.ReplaceGlobals(logger))
	r, err := relay.New(map[string]config.Provider{
		"test": {BaseURL: baseURL, APIKey: "upstream-secret"},
	})
	if err != nil {
		t.Fatal(err)
	}
	return New(r)
}

func TestRoutes(t *testing.T) {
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

func TestForwarding(t *testing.T) {
	const payload = `{"model":"test-model","messages":[{"role":"user","content":"hello"}]}`
	for _, status := range []int{200, 429, 500} {
		t.Run(http.StatusText(status), func(t *testing.T) {
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				body, err := io.ReadAll(r.Body)
				if err != nil {
					t.Error(err)
				}
				if r.Method != "POST" || r.URL.Path != "/api/v1/chat/completions" || r.URL.RawQuery != "tag=a&tag=b&value=x%2By" {
					t.Errorf("unexpected upstream request: %s %s", r.Method, r.URL)
				}
				if string(body) != payload {
					t.Errorf("request body changed: %s", body)
				}
				if r.Header.Get("Authorization") != "Bearer upstream-secret" {
					t.Error("upstream authorization was not replaced")
				}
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
				w.WriteHeader(status)
				_, _ = io.WriteString(w, `{"result":"unchanged"}`)
			}))
			defer upstream.Close()

			core, logs := observer.New(zap.DebugLevel)
			engine := testRouter(t, upstream.URL+"/api/v1/", zap.New(core))
			req := httptest.NewRequestWithContext(t.Context(), "POST", "/v1/chat/completions?tag=a&tag=b&value=x%2By", strings.NewReader(payload))
			req.Header.Set("X-Provider", " test ")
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
		})
	}
}

func TestUpstreamConnectionFailure(t *testing.T) {
	upstream := httptest.NewServer(http.NotFoundHandler())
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
	entries := logs.FilterMessage("upstream request failed").All()
	if len(entries) != 1 || entries[0].Level != zap.ErrorLevel || entries[0].ContextMap()["provider"] != "test" {
		t.Fatalf("missing Zap upstream error: %v", entries)
	}
}

func TestSSEFlushesBeforeUpstreamCompletes(t *testing.T) {
	const first = "event: token\nid: 1\ndata: {\"text\":\"hello\"}\n\n"
	const last = "data: [DONE]\n\n"
	release := make(chan struct{})
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream; charset=utf-8")
		_, _ = io.WriteString(w, first)
		w.(http.Flusher).Flush()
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
	buf := make([]byte, len(first))
	if _, err := io.ReadFull(resp.Body, buf); err != nil {
		t.Fatalf("first event was buffered until upstream completed: %v", err)
	}
	if string(buf) != first {
		t.Fatalf("SSE event changed: %q", buf)
	}
	close(release)
	rest, err := io.ReadAll(resp.Body)
	if err != nil || string(rest) != last {
		t.Fatalf("SSE ending changed: %q, %v", rest, err)
	}
}

func TestClientDisconnectCancelsUpstream(t *testing.T) {
	canceled := make(chan struct{})
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = io.WriteString(w, "data: ready\n\n")
		w.(http.Flusher).Flush()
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
	_ = resp.Body.Close()
	select {
	case <-canceled:
	case <-ctx.Done():
		t.Fatal("client disconnect did not cancel upstream")
	}
}

func TestRecovery(t *testing.T) {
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
			entries := logs.FilterMessage("panic recovered").All()
			if len(entries) != 1 || entries[0].Level != zap.ErrorLevel || entries[0].ContextMap()["stack"] == "" {
				t.Fatalf("missing Zap panic log: %v", entries)
			}
		})
	}
}
