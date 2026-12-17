// refactor_regression_test.go covers safety and lifecycle regressions introduced
// by the refactor: capability enforcement, routing-field isolation, bounded
// replay storage, DB state uncertainty and OpenAI error-format middleware order.
package router_test

import (
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/coustea/ModelGate/internal/database"
	"go.uber.org/zap"
	"gorm.io/gorm"
)

// TestChatRejectsUnsupportedCapabilitiesAndRoutingOverrides verifies that
// capabilities and trusted routing fields are enforced before any pending row
// is created or provider request is sent.
func TestChatRejectsUnsupportedCapabilitiesAndRoutingOverrides(t *testing.T) {
	var called atomic.Bool
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		called.Store(true)
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, providerUsageResponse)
	}))
	defer upstream.Close()
	env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
	apiKey, _ := env.createKey(userAlice, "capability", 0)
	auth := "Bearer " + apiKey

	cases := []struct {
		name, body, want string
	}{
		{
			name: "vision on text-only model",
			body: `{"model":"small-model","messages":[{"role":"user","content":[{"type":"image_url","image_url":{"url":"https://example.test/a.png"}}]}]}`,
			want: "media input not supported",
		},
		{
			name: "tools on tool-less model",
			body: `{"model":"small-model","messages":[{"role":"user","content":"hi"}],"tools":[{"type":"function","function":{"name":"f"}}]}`,
			want: "tools are not supported",
		},
		{
			name: "caller provider override",
			body: `{"model":"test-model","provider":"nvidia","messages":[{"role":"user","content":"hi"}]}`,
			want: "cannot override server routing",
		},
		{
			name: "caller base_url override",
			body: `{"model":"test-model","base_url":"https://evil.example/v1","messages":[{"role":"user","content":"hi"}]}`,
			want: "cannot override server routing",
		},
		{
			name: "caller api_key override",
			body: `{"model":"test-model","api_key":"sk-evil","messages":[{"role":"user","content":"hi"}]}`,
			want: "cannot override server routing",
		},
		{
			name: "large response_format schema is budgeted",
			body: fmt.Sprintf(`{"model":"small-model","messages":[{"role":"user","content":"hi"}],"response_format":{"type":"json_schema","json_schema":{"name":"x","schema":{"type":"object","description":%q}}}}`, strings.Repeat("schema ", 3000)),
			want: "exceed input budget",
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			rec := env.request("POST", "/v1/chat/completions", auth, tc.body, map[string]string{"X-Run-ID": "run-rejected"})
			if rec.Code != http.StatusBadRequest || !strings.Contains(rec.Body.String(), tc.want) {
				t.Fatalf("got %d %s, want 400 containing %q", rec.Code, rec.Body.String(), tc.want)
			}
			if called.Load() {
				t.Fatal("rejected request reached the upstream provider")
			}
			if rows := usageRows(t, env); len(rows) != 0 {
				t.Fatalf("rejected request must not create Pending/Usage rows: %+v", rows)
			}
		})
	}
}

// TestCallIDReplayIsBoundedAndKeepsOnlySafeHeaders verifies that replay preserves
// status/content type/cache metadata, regenerates request IDs, never stores an
// over-limit body, and does not turn big-body idempotency into another call.
func TestCallIDReplayIsBoundedAndKeepsOnlySafeHeaders(t *testing.T) {
	const body = `{"model":"test-model","seed":1,"messages":[{"role":"user","content":"hi"}]}`

	t.Run("safe response headers are replayed with a fresh request id", func(t *testing.T) {
		var calls atomic.Int32
		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			calls.Add(1)
			w.Header().Set("Content-Type", "application/json")
			w.Header().Set("Cache-Control", "max-age=7")
			w.Header().Set("X-Secret-Response", "do-not-replay")
			w.Header().Set("X-Request-ID", "upstream-request-id")
			_, _ = io.WriteString(w, providerUsageResponse)
		}))
		defer upstream.Close()
		env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
		apiKey, _ := env.createKey(userAlice, "replay-headers", 0)
		headers := map[string]string{"X-Run-ID": "run-headers", "X-Call-ID": "call-headers"}

		first := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, body, headers)
		if first.Code != http.StatusOK || first.Header().Get("Cache-Control") != "max-age=7" {
			t.Fatalf("first response missing upstream headers: %d %v", first.Code, first.Header())
		}
		if firstID := first.Header().Get("X-Request-ID"); firstID == "" || firstID == "upstream-request-id" {
			t.Fatalf("gateway request ID was not generated: %q", firstID)
		}
		second := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, body, headers)
		if second.Code != http.StatusOK || second.Body.String() != first.Body.String() ||
			second.Header().Get("Cache-Control") != "max-age=7" ||
			second.Header().Get("Content-Type") != "application/json" {
			t.Fatalf("replay did not preserve status/body/safe headers: %d %v %s", second.Code, second.Header(), second.Body.String())
		}
		if second.Header().Get("X-Request-ID") == "" || second.Header().Get("X-Request-ID") == first.Header().Get("X-Request-ID") {
			t.Fatal("replay must receive a fresh gateway request ID")
		}
		if second.Header().Get("X-Secret-Response") != "" {
			t.Fatal("non-allowlisted upstream response header leaked through replay")
		}
		if calls.Load() != 1 {
			t.Fatalf("provider called %d times, want 1", calls.Load())
		}
	})

	t.Run("oversized completed response is not replayable and never re-calls upstream", func(t *testing.T) {
		var calls atomic.Int32
		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			calls.Add(1)
			w.Header().Set("Content-Type", "application/json")
			_, _ = io.WriteString(w, fmt.Sprintf(`{"id":"big","object":"chat.completion","model":"test-model","choices":[{"index":0,"message":{"role":"assistant","content":%q},"finish_reason":"stop"}],"usage":{"prompt_tokens":10,"completion_tokens":4,"total_tokens":14}}`, strings.Repeat("x", 2048)))
		}))
		defer upstream.Close()
		env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
		env.usage.MaxReplayBody = 512
		apiKey, _ := env.createKey(userAlice, "replay-too-big", 0)
		headers := map[string]string{"X-Run-ID": "run-big", "X-Call-ID": "call-big"}

		first := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, body, headers)
		if first.Code != http.StatusOK {
			t.Fatalf("first response failed: %d %s", first.Code, first.Body.String())
		}
		rows := usageRows(t, env)
		if len(rows) != 1 || rows[0].Status != database.UsageStatusCompleted ||
			rows[0].Replayable || rows[0].ResponseBody != "" ||
			rows[0].InputTokens != 10 || rows[0].OutputTokens != 4 ||
			rows[0].ResponseStatus != http.StatusOK {
			t.Fatalf("oversized response must complete usage without body storage: %+v", rows)
		}
		again := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, body, headers)
		if again.Code != http.StatusConflict || !strings.Contains(again.Body.String(), "without replayable response") {
			t.Fatalf("oversized completed call must return explicit conflict, got %d %s", again.Code, again.Body.String())
		}
		if calls.Load() != 1 || len(usageRows(t, env)) != 1 {
			t.Fatalf("oversized replay must not call upstream or add usage: calls=%d", calls.Load())
		}
	})

	t.Run("response body is never stored without a call id", func(t *testing.T) {
		upstream, _ := newCountingUpstream(t)
		env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
		apiKey, _ := env.createKey(userAlice, "no-call-body", 0)
		rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, body, map[string]string{"X-Run-ID": "run-no-call-body"})
		if rec.Code != http.StatusOK {
			t.Fatalf("chat failed: %d %s", rec.Code, rec.Body.String())
		}
		rows := usageRows(t, env)
		if len(rows) != 1 || rows[0].Replayable || rows[0].ResponseBody != "" || rows[0].ResponseStatus != 0 {
			t.Fatalf("call without X-Call-ID must not store replay data: %+v", rows)
		}
	})
}

// TestCallIDLookupFailureReturns503 verifies that a unique-key collision whose
// existing state cannot be read is a storage failure, not permission to forward.
func TestCallIDLookupFailureReturns503(t *testing.T) {
	upstream, calls := newCountingUpstream(t)
	env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
	apiKey, _ := env.createKey(userAlice, "lookup-failure", 0)
	body := `{"model":"test-model","seed":1,"messages":[{"role":"user","content":"hi"}]}`
	headers := map[string]string{"X-Run-ID": "run-lookup-failure", "X-Call-ID": "call-lookup-failure"}

	first := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, body, headers)
	if first.Code != http.StatusOK {
		t.Fatalf("first request failed: %d %s", first.Code, first.Body.String())
	}
	if err := env.db.Callback().Query().Before("gorm:query").Register("test_fail_usage_lookup", func(tx *gorm.DB) {
		if tx.Statement != nil && tx.Statement.Table == "usage_records" {
			tx.AddError(errors.New("usage lookup unavailable"))
		}
	}); err != nil {
		t.Fatal(err)
	}
	second := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, body, headers)
	if second.Code != http.StatusServiceUnavailable || !strings.Contains(second.Body.String(), "usage state unavailable") {
		t.Fatalf("unreadable existing state must return 503, got %d %s", second.Code, second.Body.String())
	}
	if calls.Load() != 1 {
		t.Fatalf("provider called %d times after uncertain state, want 1", calls.Load())
	}
}

// TestV1ErrorsUseOpenAIFormatEverywhere verifies middleware ordering for auth
// failures and 404/405 responses under /v1, while management routes keep the envelope.
func TestV1ErrorsUseOpenAIFormatEverywhere(t *testing.T) {
	env := newTestEnv(t, 60, nil, zap.NewNop())
	checkOpenAI := func(t *testing.T, rec *httptest.ResponseRecorder, status int) {
		t.Helper()
		if rec.Code != status || !strings.Contains(rec.Body.String(), `"error"`) ||
			!strings.Contains(rec.Body.String(), `"message"`) {
			t.Fatalf("expected %d OpenAI error, got %d %s", status, rec.Code, rec.Body.String())
		}
	}
	checkOpenAI(t, env.request("POST", "/v1/chat/completions", "", `{"model":"test-model","messages":[]}`, nil), http.StatusUnauthorized)
	checkOpenAI(t, env.request("POST", "/v1/chat/completions", "Bearer not-a-key", `{"model":"test-model","messages":[]}`, nil), http.StatusUnauthorized)
	checkOpenAI(t, env.request("GET", "/v1/no-such-route", "", "", nil), http.StatusNotFound)
	checkOpenAI(t, env.request("GET", "/v1/chat/completions", "", "", nil), http.StatusMethodNotAllowed)
	checkOpenAI(t, env.request("POST", "/v1/models/spec", "", "", nil), http.StatusMethodNotAllowed)

	// Non-/v1 routes keep the management envelope for 401/404/405.
	if rec := env.request("GET", "/api-keys", "", "", nil); rec.Code != http.StatusUnauthorized || !strings.Contains(rec.Body.String(), `"code":401`) {
		t.Fatalf("management 401 must keep envelope: %d %s", rec.Code, rec.Body.String())
	}
	if rec := env.request("GET", "/missing", "", "", nil); rec.Code != http.StatusNotFound || !strings.Contains(rec.Body.String(), `"code":404`) {
		t.Fatalf("management 404 must keep envelope: %d %s", rec.Code, rec.Body.String())
	}
	if rec := env.request("POST", "/health", "", "", nil); rec.Code != http.StatusMethodNotAllowed || !strings.Contains(rec.Body.String(), `"code":405`) {
		t.Fatalf("management 405 must keep envelope: %d %s", rec.Code, rec.Body.String())
	}
}

// TestBodyLimitsAndTrailingJSON checks the shared decoder on all relevant routes.
func TestBodyLimitsAndTrailingJSON(t *testing.T) {
	env := newTestEnv(t, 60, nil, zap.NewNop())
	apiKey, _ := env.createKey(userAlice, "body-limits", 0)
	auth := "Bearer " + apiKey
	validChat := `{"model":"test-model","messages":[{"role":"user","content":"hi"}]}`

	for _, tc := range []struct {
		name, path, body string
		status           int
	}{
		{"chat trailing JSON", "/v1/chat/completions", validChat + ` {"x":1}`, http.StatusBadRequest},
		{"tokenize trailing JSON", "/v1/tokenize", `{"model":"test-model","messages":[]} {}`, http.StatusBadRequest},
		{"tokenize malformed JSON", "/v1/tokenize", `{bad`, http.StatusBadRequest},
		{"usage query oversized body", "/v1/usage/query", strings.Repeat(" ", 1<<20+1) + `{"run_ids":["run-1"]}`, http.StatusRequestEntityTooLarge},
		{"usage query trailing JSON", "/v1/usage/query", `{"run_ids":["run-1"]} {}`, http.StatusBadRequest},
	} {
		t.Run(tc.name, func(t *testing.T) {
			method := "POST"
			rec := env.request(method, tc.path, auth, tc.body, nil)
			if rec.Code != tc.status {
				t.Fatalf("got %d %s, want %d", rec.Code, rec.Body.String(), tc.status)
			}
		})
	}
	rec := env.request("POST", "/api-keys", "Bearer "+env.token(userAlice), `{"name":"x","expires_in":0} {}`, nil)
	if rec.Code != http.StatusBadRequest {
		t.Fatalf("api key create trailing JSON: %d %s", rec.Code, rec.Body.String())
	}
}
