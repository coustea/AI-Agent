// usage_lifecycle_test.go 验证 unknown 终态、同步写库顺序、客户端取消落库与写库失败时的失败策略。
package router_test

import (
	"bufio"
	"context"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/coustea/ModelGate/internal/database"
	"go.uber.org/zap"
	"go.uber.org/zap/zaptest/observer"
	"gorm.io/gorm"
)

func isUsageRecordStatement(tx *gorm.DB) bool {
	if tx.Statement == nil {
		return false
	}
	if _, ok := tx.Statement.Model.(*database.UsageRecord); ok {
		return true
	}
	return tx.Statement.Table == "usage_records"
}

func assertUnknownRunUsage(t *testing.T, env *testEnv, apiKey, runID string) {
	t.Helper()
	rec := env.request("GET", "/v1/usage/runs/"+runID, "Bearer "+apiKey, "", nil)
	if rec.Code != http.StatusOK {
		t.Fatalf("query run usage: %d %s", rec.Code, rec.Body.String())
	}
	summary := decodeObject(t, rec.Body.Bytes())
	if summary["model_calls"] != float64(1) || summary["unknown_calls"] != float64(1) ||
		summary["pending_calls"] != float64(0) || summary["complete"] != false ||
		summary["usage_source"] != "unknown" || summary["input_tokens"] != nil ||
		summary["total_tokens"] != nil || summary["cached_tokens"] != float64(0) {
		t.Fatalf("unexpected unknown run summary: %v", summary)
	}
}

func TestUnknownUsageTerminalStates(t *testing.T) {
	t.Run("upstream non-2xx marks unknown", func(t *testing.T) {
		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusServiceUnavailable)
			_, _ = io.WriteString(w, `{"error":"busy"}`)
		}))
		defer upstream.Close()
		env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
		apiKey, _ := env.createKey(userAlice, "unknown-503", 0)

		rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey,
			`{"model":"test-model","messages":[{"role":"user","content":"hi"}]}`,
			map[string]string{"X-Run-ID": "run-unknown-503"})
		if rec.Code != http.StatusServiceUnavailable || rec.Body.String() != `{"error":"busy"}` {
			t.Fatalf("upstream error changed: %d %s", rec.Code, rec.Body.String())
		}
		if rec.Header().Get("X-Run-ID") != "run-unknown-503" {
			t.Fatalf("run header not echoed on error: %v", rec.Header())
		}
		rows := usageRows(t, env)
		if len(rows) != 1 || rows[0].Status != database.UsageStatusUnknown ||
			rows[0].UsageSource != database.UsageSourceUnknown ||
			rows[0].InputTokens != 0 || rows[0].OutputTokens != 0 || rows[0].TotalTokens != 0 ||
			rows[0].CachedTokens != 0 || rows[0].RunID != "run-unknown-503" {
			t.Fatalf("expected unknown terminal record, got %+v", rows)
		}
		assertUnknownRunUsage(t, env, apiKey, "run-unknown-503")
	})

	t.Run("upstream connection failure marks unknown", func(t *testing.T) {
		upstream := httptest.NewServer(http.NotFoundHandler())
		upstream.Close()
		env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
		apiKey, _ := env.createKey(userAlice, "unknown-conn", 0)

		rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey,
			`{"model":"test-model","messages":[{"role":"user","content":"hi"}]}`,
			map[string]string{"X-Run-ID": "run-unknown-conn"})
		if rec.Code != http.StatusBadGateway {
			t.Fatalf("expected 502, got %d %s", rec.Code, rec.Body.String())
		}
		rows := usageRows(t, env)
		if len(rows) != 1 || rows[0].Status != database.UsageStatusUnknown ||
			rows[0].UsageSource != database.UsageSourceUnknown || rows[0].TotalTokens != 0 {
			t.Fatalf("expected unknown terminal record, got %+v", rows)
		}
		assertUnknownRunUsage(t, env, apiKey, "run-unknown-conn")
	})

	t.Run("unsupported tokenizer is rejected before upstream", func(t *testing.T) {
		var called atomic.Bool
		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			called.Store(true)
			w.WriteHeader(http.StatusOK)
		}))
		defer upstream.Close()
		env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
		apiKey, _ := env.createKey(userAlice, "unsupported-tokenizer", 0)

		rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey,
			`{"model":"bad-tokenizer","stream":true,"messages":[{"role":"user","content":"hi"}]}`,
			map[string]string{"X-Run-ID": "run-bad-tokenizer"})
		if rec.Code != http.StatusInternalServerError {
			t.Fatalf("expected hard tokenizer failure, got %d %s", rec.Code, rec.Body.String())
		}
		if called.Load() {
			t.Fatal("unsupported tokenizer must be rejected before calling upstream")
		}
		if rows := usageRows(t, env); len(rows) != 0 {
			t.Fatalf("rejected request must not create usage records: %+v", rows)
		}
	})

	t.Run("non-JSON success marks unknown", func(t *testing.T) {
		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "text/plain")
			_, _ = io.WriteString(w, "plain")
		}))
		defer upstream.Close()
		env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
		apiKey, _ := env.createKey(userAlice, "unknown-plain", 0)

		rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey,
			`{"model":"test-model","messages":[{"role":"user","content":"hi"}]}`,
			map[string]string{"X-Run-ID": "run-unknown-plain"})
		if rec.Code != http.StatusOK || rec.Body.String() != "plain" {
			t.Fatalf("plain response changed: %d %q", rec.Code, rec.Body.String())
		}
		assertUnknownRunUsage(t, env, apiKey, "run-unknown-plain")
	})
}

func TestSSEUsageStaysPendingUntilStreamCompletes(t *testing.T) {
	const usageChunk = `{"id":"s1","object":"chat.completion.chunk","created":1,"model":"test-model","choices":[],"usage":{"prompt_tokens":12,"completion_tokens":4,"total_tokens":16,"prompt_tokens_details":{"cached_tokens":2}}}`
	release := make(chan struct{})
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		flusher := w.(http.Flusher)
		_, _ = io.WriteString(w, "data: {\"id\":\"s1\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"test-model\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"hel\"},\"finish_reason\":null}]}\n\n")
		_, _ = io.WriteString(w, "data: "+usageChunk+"\n\n")
		flusher.Flush()
		// 上游在发出 usage 分片后阻塞连接，客户端读到分片时必须已经能查询到 completed 记录。
		select {
		case <-release:
			_, _ = io.WriteString(w, "data: [DONE]\n\n")
		case <-r.Context().Done():
		}
	}))
	t.Cleanup(upstream.Close)
	env := newProxyEnv(t, upstream.URL+"/v1", 60, zap.NewNop())
	apiKey, _ := env.createKey(userAlice, "sse-order", 0)
	gateway := httptest.NewServer(env.engine)
	t.Cleanup(gateway.Close)

	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	t.Cleanup(cancel)
	req, err := http.NewRequestWithContext(ctx, "POST", gateway.URL+"/v1/chat/completions",
		strings.NewReader(`{"model":"test-model","stream":true,"messages":[{"role":"user","content":"hi"}]}`))
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Authorization", "Bearer "+apiKey)
	req.Header.Set("X-Run-ID", "run-sse-order")
	resp, err := gateway.Client().Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("unexpected status: %d", resp.StatusCode)
	}

	reader := bufio.NewReader(resp.Body)
	var usageLine string
	for {
		line, err := reader.ReadString('\n')
		if err != nil {
			t.Fatalf("read SSE before usage chunk: %v", err)
		}
		if strings.Contains(line, `"usage"`) {
			usageLine = line
			break
		}
	}
	if strings.Contains(usageLine, `"usage_source"`) || !strings.Contains(usageLine, `"cached_tokens":2`) {
		t.Fatalf("SSE usage frame must remain byte-for-byte raw: %q", usageLine)
	}

	// 上游仍阻塞时查询，只能看到 pending；SSE 尚未终结，不能提前完成 Usage。
	queryRec := env.request("GET", "/v1/usage/runs/run-sse-order", "Bearer "+apiKey, "", nil)
	if queryRec.Code != http.StatusOK {
		t.Fatalf("query while streaming: %d %s", queryRec.Code, queryRec.Body.String())
	}
	summary := decodeObject(t, queryRec.Body.Bytes())
	if summary["pending_calls"] != float64(1) || summary["model_calls"] != float64(0) ||
		summary["complete"] != false || summary["input_tokens"] != nil || summary["total_tokens"] != nil {
		t.Fatalf("mid-stream usage must remain pending: %v", summary)
	}

	close(release)
	rest, err := io.ReadAll(resp.Body)
	if err != nil || !strings.Contains(string(rest), "data: [DONE]") {
		t.Fatalf("stream tail missing DONE: %q %v", rest, err)
	}
	row := waitForUsageRow(t, env, "run-sse-order", database.UsageStatusCompleted)
	if row.UsageSource != "provider" || row.InputTokens != 12 || row.OutputTokens != 4 ||
		row.TotalTokens != 16 || row.CachedTokens != 2 {
		t.Fatalf("completed stream usage mismatch: %+v", row)
	}
}

func TestUsagePersistedWhenClientCancels(t *testing.T) {
	upstreamCanceled := make(chan struct{})
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = io.WriteString(w, "data: {\"id\":\"s1\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"test-model\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"hello\"},\"finish_reason\":null}]}\n\n")
		// 已收到可靠供应商 Usage，但流并未终结（没有 DONE/EOF）。此时客户端
		// 断开仍必须是 unknown，不能因为见过 usage 字段就提前 completed。
		_, _ = io.WriteString(w, "data: {\"id\":\"s1\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"test-model\",\"choices\":[],\"usage\":{\"prompt_tokens\":10,\"completion_tokens\":4,\"total_tokens\":14}}\n\n")
		w.(http.Flusher).Flush()
		<-r.Context().Done()
		close(upstreamCanceled)
	}))
	t.Cleanup(upstream.Close)
	env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
	apiKey, _ := env.createKey(userAlice, "client-cancel", 0)
	gateway := httptest.NewServer(env.engine)
	t.Cleanup(gateway.Close)

	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, "POST", gateway.URL+"/v1/chat/completions",
		strings.NewReader(`{"model":"test-model","stream":true,"messages":[{"role":"user","content":"hi"}]}`))
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Authorization", "Bearer "+apiKey)
	req.Header.Set("X-Run-ID", "run-client-cancel")
	resp, err := gateway.Client().Do(req)
	if err != nil {
		t.Fatal(err)
	}
	reader := bufio.NewReader(resp.Body)
	for {
		line, err := reader.ReadString('\n')
		if err != nil {
			_ = resp.Body.Close()
			t.Fatal(err)
		}
		if strings.Contains(line, `"usage"`) {
			break
		}
	}
	// 客户端读到 usage 事件后、收到流的终结信号前主动断开连接。
	cancel()
	_ = resp.Body.Close()

	select {
	case <-upstreamCanceled:
	case <-time.After(3 * time.Second):
		t.Fatal("upstream request was not canceled")
	}
	row := waitForUsageRow(t, env, "run-client-cancel", database.UsageStatusUnknown)
	if row.UsageSource != database.UsageSourceUnknown || !row.Streaming ||
		row.InputTokens != 0 || row.OutputTokens != 0 || row.TotalTokens != 0 || row.Replayable {
		t.Fatalf("client cancellation must persist unknown, not estimated usage: %+v", row)
	}
}

func TestUsageWriteFailureKeepsResponse(t *testing.T) {
	t.Run("final update failure leaves pending row", func(t *testing.T) {
		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			_, _ = io.WriteString(w, `{
				"id":"chatcmpl-write-fail","object":"chat.completion","model":"test-model",
				"choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],
				"usage":{"prompt_tokens":10,"completion_tokens":4,"total_tokens":14}
			}`)
		}))
		defer upstream.Close()
		env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
		apiKey, _ := env.createKey(userAlice, "write-fail-update", 0)
		if err := env.db.Callback().Update().Before("gorm:update").Register("fail_usage_update", func(tx *gorm.DB) {
			if isUsageRecordStatement(tx) {
				tx.AddError(errors.New("injected update failure"))
			}
		}); err != nil {
			t.Fatal(err)
		}

		rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey,
			`{"model":"test-model","messages":[{"role":"user","content":"hi"}]}`,
			map[string]string{"X-Run-ID": "run-write-fail"})
		if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"total_tokens":14`) {
			t.Fatalf("model response must be preserved: %d %s", rec.Code, rec.Body.String())
		}
		rows := usageRows(t, env)
		if len(rows) != 1 || rows[0].Status != database.UsageStatusPending || rows[0].TotalTokens != 0 {
			t.Fatalf("failed update must leave pending row: %+v", rows)
		}
		query := env.request("GET", "/v1/usage/runs/run-write-fail", "Bearer "+apiKey, "", nil)
		summary := decodeObject(t, query.Body.Bytes())
		if summary["pending_calls"] != float64(1) || summary["model_calls"] != float64(0) ||
			summary["complete"] != false || summary["total_tokens"] != nil {
			t.Fatalf("pending row must surface incomplete usage: %v", summary)
		}
	})

	t.Run("pending insert failure stops upstream and returns 503", func(t *testing.T) {
		var called atomic.Bool
		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			called.Store(true)
			w.Header().Set("Content-Type", "application/json")
			_, _ = io.WriteString(w, `{
				"id":"chatcmpl-write-fail-insert","object":"chat.completion","model":"test-model",
				"choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],
				"usage":{"prompt_tokens":10,"completion_tokens":4,"total_tokens":14}
			}`)
		}))
		defer upstream.Close()
		core, logs := observer.New(zap.DebugLevel)
		env := newProxyEnv(t, upstream.URL, 60, zap.New(core))
		apiKey, _ := env.createKey(userAlice, "write-fail-insert", 0)
		if err := env.db.Callback().Create().Before("gorm:create").Register("fail_usage_create", func(tx *gorm.DB) {
			if isUsageRecordStatement(tx) {
				tx.AddError(errors.New("injected create failure"))
			}
		}); err != nil {
			t.Fatal(err)
		}

		rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey,
			`{"model":"test-model","messages":[{"role":"user","content":"hi"}]}`,
			map[string]string{"X-Run-ID": "run-write-fail-insert", "X-Call-ID": "call-write-fail"})
		if rec.Code != http.StatusServiceUnavailable || !strings.Contains(rec.Body.String(), "usage state unavailable") {
			t.Fatalf("unconfirmed idempotency state must fail closed with 503: %d %s", rec.Code, rec.Body.String())
		}
		if rec.Header().Get("X-Call-ID") != "call-write-fail" || rec.Header().Get("X-Run-ID") != "run-write-fail-insert" {
			t.Fatalf("call headers not echoed: %v", rec.Header())
		}
		if called.Load() {
			t.Fatal("provider was called although pending usage could not be registered")
		}
		if rows := usageRows(t, env); len(rows) != 0 {
			t.Fatalf("expected missing usage rows, got %+v", rows)
		}
		if len(logs.FilterMessage("register pending usage failed").All()) == 0 {
			t.Fatal("pending insert failure was not logged")
		}
		query := env.request("GET", "/v1/usage/runs/run-write-fail-insert", "Bearer "+apiKey, "", nil)
		summary := decodeObject(t, query.Body.Bytes())
		if summary["model_calls"] != float64(0) || summary["pending_calls"] != float64(0) ||
			summary["complete"] != false || summary["usage_source"] != "unknown" {
			t.Fatalf("missing records must surface as empty unknown summary: %v", summary)
		}
	})
}
