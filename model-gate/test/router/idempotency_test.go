// idempotency_test.go 验证 X-Call-ID 请求幂等、并发唯一约束与调用关联头回显/校验。
package router_test

import (
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/coustea/ModelGate/internal/database"
	"go.uber.org/zap"
)

const providerUsageResponse = `{
	"id":"chatcmpl-idem","object":"chat.completion","model":"test-model",
	"choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],
	"usage":{"prompt_tokens":10,"completion_tokens":4,"total_tokens":14,"prompt_tokens_details":{"cached_tokens":2}}
}`

func newCountingUpstream(t *testing.T) (*httptest.Server, *atomic.Int32) {
	t.Helper()
	var calls atomic.Int32
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, providerUsageResponse)
	}))
	t.Cleanup(upstream.Close)
	return upstream, &calls
}

func TestCallIDIdempotency(t *testing.T) {
	const body = `{"model":"test-model","seed":1,"messages":[{"role":"user","content":"hi"}]}`

	t.Run("completed non-stream replays saved response", func(t *testing.T) {
		upstream, calls := newCountingUpstream(t)
		env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
		apiKey, keyID := env.createKey(userAlice, "replay", 0)
		headers := map[string]string{"X-Run-ID": "run-replay", "X-Call-ID": "call-replay"}

		first := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, body, headers)
		if first.Code != http.StatusOK {
			t.Fatalf("first request failed: %d %s", first.Code, first.Body.String())
		}
		if first.Header().Get("X-Call-ID") != "call-replay" || first.Header().Get("X-Run-ID") != "run-replay" {
			t.Fatalf("call headers not echoed: %v", first.Header())
		}
		rows := usageRows(t, env)
		if len(rows) != 1 {
			t.Fatalf("expected 1 usage record, got %d", len(rows))
		}
		row := rows[0]
		if row.Status != database.UsageStatusCompleted || row.CallID == nil || *row.CallID != "call-replay" ||
			row.RunID != "run-replay" || row.APIKeyID != keyID || row.Model != "test-model" ||
			row.RequestHash != requestFingerprint(t, body) || row.Streaming || !row.Replayable ||
			row.ResponseStatus != http.StatusOK || row.ResponseContentType != "application/json" ||
			row.ResponseBody != first.Body.String() {
			t.Fatalf("unexpected idempotent record: %+v", row)
		}
		if row.CachedTokens != 2 || row.InputTokens != 10 || row.OutputTokens != 4 || row.TotalTokens != 14 {
			t.Fatalf("unexpected record usage: %+v", row)
		}

		// 相同 JSON 内容但键顺序不同，应视为同一请求指纹并直接重放已保存响应。
		reordered := `{"messages":[{"content":"hi","role":"user"}],"seed":1,"model":"test-model"}`
		second := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, reordered, headers)
		if second.Code != http.StatusOK || second.Body.String() != first.Body.String() {
			t.Fatalf("replay mismatch: %d %q vs %q", second.Code, second.Body.String(), first.Body.String())
		}
		if second.Header().Get("Content-Type") != "application/json" || second.Header().Get("X-Call-ID") != "call-replay" {
			t.Fatalf("replay headers mismatch: %v", second.Header())
		}
		if calls.Load() != 1 {
			t.Fatalf("provider called %d times, want 1", calls.Load())
		}
		if len(usageRows(t, env)) != 1 {
			t.Fatalf("replay must not add usage records")
		}
	})

	t.Run("same call id with different request conflicts", func(t *testing.T) {
		upstream, calls := newCountingUpstream(t)
		env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
		apiKey, _ := env.createKey(userAlice, "different", 0)
		headers := map[string]string{"X-Run-ID": "run-different", "X-Call-ID": "call-different"}

		if rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, body, headers); rec.Code != http.StatusOK {
			t.Fatalf("first request failed: %d %s", rec.Code, rec.Body.String())
		}
		changed := `{"model":"test-model","seed":2,"messages":[{"role":"user","content":"hi"}]}`
		rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, changed, headers)
		if rec.Code != http.StatusConflict || !strings.Contains(rec.Body.String(), "different request") ||
			!strings.Contains(rec.Body.String(), `"error"`) {
			t.Fatalf("expected 409 conflict, got %d %s", rec.Code, rec.Body.String())
		}
		if rec.Header().Get("X-Call-ID") != "call-different" || rec.Header().Get("X-Run-ID") != "run-different" {
			t.Fatalf("conflict response must echo headers: %v", rec.Header())
		}
		if calls.Load() != 1 || len(usageRows(t, env)) != 1 {
			t.Fatalf("conflict must not call provider or add usage: calls=%d rows=%d", calls.Load(), len(usageRows(t, env)))
		}
	})

	t.Run("in-progress call id conflicts without waiting", func(t *testing.T) {
		var calls atomic.Int32
		started := make(chan struct{})
		release := make(chan struct{})
		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if calls.Add(1) == 1 {
				close(started)
				<-release
			}
			w.Header().Set("Content-Type", "application/json")
			_, _ = io.WriteString(w, providerUsageResponse)
		}))
		defer upstream.Close()
		env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
		apiKey, _ := env.createKey(userAlice, "in-progress", 0)
		headers := map[string]string{"X-Run-ID": "run-progress", "X-Call-ID": "call-progress"}

		firstCh := make(chan *httptest.ResponseRecorder, 1)
		go func() {
			firstCh <- env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, body, headers)
		}()
		select {
		case <-started:
		case <-time.After(3 * time.Second):
			t.Fatal("first request never reached provider")
		}

		rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, body, headers)
		if rec.Code != http.StatusConflict || !strings.Contains(rec.Body.String(), "in progress") {
			t.Fatalf("expected in-progress conflict, got %d %s", rec.Code, rec.Body.String())
		}
		changed := `{"model":"test-model","seed":2,"messages":[{"role":"user","content":"hi"}]}`
		rec = env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, changed, headers)
		if rec.Code != http.StatusConflict || !strings.Contains(rec.Body.String(), "different request") {
			t.Fatalf("expected different-request conflict, got %d %s", rec.Code, rec.Body.String())
		}
		if calls.Load() != 1 {
			t.Fatalf("provider called %d times while in progress, want 1", calls.Load())
		}

		close(release)
		first := <-firstCh
		if first.Code != http.StatusOK {
			t.Fatalf("first request failed after release: %d %s", first.Code, first.Body.String())
		}
		replay := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, body, headers)
		if replay.Code != http.StatusOK || replay.Body.String() != first.Body.String() {
			t.Fatalf("expected replay after completion: %d %q", replay.Code, replay.Body.String())
		}
		if calls.Load() != 1 || len(usageRows(t, env)) != 1 {
			t.Fatalf("completed call must not repeat provider or usage")
		}
	})

	t.Run("completed streaming call id cannot be replayed", func(t *testing.T) {
		var calls atomic.Int32
		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			calls.Add(1)
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = io.WriteString(w, "data: {\"id\":\"s1\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"test-model\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"hi\"},\"finish_reason\":\"stop\"}]}\n\n")
			_, _ = io.WriteString(w, "data: {\"id\":\"s1\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"test-model\",\"choices\":[],\"usage\":{\"prompt_tokens\":10,\"completion_tokens\":4,\"total_tokens\":14}}\n\n")
			_, _ = io.WriteString(w, "data: [DONE]\n\n")
		}))
		defer upstream.Close()
		env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
		apiKey, _ := env.createKey(userAlice, "stream-replay", 0)
		headers := map[string]string{"X-Run-ID": "run-stream-replay", "X-Call-ID": "call-stream-replay"}
		streamBody := `{"model":"test-model","stream":true,"messages":[{"role":"user","content":"hi"}]}`

		first := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, streamBody, headers)
		if first.Code != http.StatusOK {
			t.Fatalf("stream request failed: %d %s", first.Code, first.Body.String())
		}
		rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, streamBody, headers)
		if rec.Code != http.StatusConflict || !strings.Contains(rec.Body.String(), "streaming request") {
			t.Fatalf("expected streaming replay conflict, got %d %s", rec.Code, rec.Body.String())
		}
		if calls.Load() != 1 || len(usageRows(t, env)) != 1 {
			t.Fatalf("stream replay must not call provider or add usage")
		}
	})

	t.Run("completed without saved response conflicts", func(t *testing.T) {
		upstream, calls := newCountingUpstream(t)
		env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
		apiKey, keyID := env.createKey(userAlice, "no-saved", 0)
		hash := requestFingerprint(t, body)
		callID := "call-no-saved"
		insertUsageRecord(t, env, database.UsageRecord{
			RunID: "run-no-saved", CallID: &callID, UserID: userAlice, APIKeyID: keyID,
			Status: database.UsageStatusCompleted, UsageSource: database.UsageSourceProvider,
			RequestHash: hash, InputTokens: 1, OutputTokens: 1, TotalTokens: 2,
			ResponseStatus: 0,
		})
		rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, body,
			map[string]string{"X-Run-ID": "run-no-saved", "X-Call-ID": callID})
		if rec.Code != http.StatusConflict || !strings.Contains(rec.Body.String(), "without replayable response") {
			t.Fatalf("expected conflict for missing saved response, got %d %s", rec.Code, rec.Body.String())
		}
		if calls.Load() != 0 {
			t.Fatal("provider must not be called for completed call id")
		}
	})

	t.Run("unknown call id conflicts", func(t *testing.T) {
		upstream, calls := newCountingUpstream(t)
		env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
		apiKey, keyID := env.createKey(userAlice, "unknown-call", 0)
		hash := requestFingerprint(t, body)
		callID := "call-unknown-row"
		insertUsageRecord(t, env, database.UsageRecord{
			RunID: "run-unknown-row", CallID: &callID, UserID: userAlice, APIKeyID: keyID,
			Status: database.UsageStatusUnknown, UsageSource: database.UsageSourceUnknown,
			RequestHash: hash,
		})
		rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, body,
			map[string]string{"X-Run-ID": "run-unknown-row", "X-Call-ID": callID})
		if rec.Code != http.StatusConflict || !strings.Contains(rec.Body.String(), "ended without usage") {
			t.Fatalf("expected unknown call conflict, got %d %s", rec.Code, rec.Body.String())
		}
		if calls.Load() != 0 {
			t.Fatal("provider must not be called for unknown call id")
		}
	})

	t.Run("concurrent same call id calls provider once", func(t *testing.T) {
		var calls atomic.Int32
		started := make(chan struct{})
		release := make(chan struct{})
		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if calls.Add(1) == 1 {
				close(started)
			}
			<-release
			w.Header().Set("Content-Type", "application/json")
			_, _ = io.WriteString(w, providerUsageResponse)
		}))
		defer upstream.Close()
		env := newProxyEnv(t, upstream.URL, 1000, zap.NewNop())
		apiKey, _ := env.createKey(userAlice, "concurrent-call", 0)
		headers := map[string]string{"X-Run-ID": "run-concurrent", "X-Call-ID": "call-concurrent"}

		const requests = 8
		responses := make(chan *httptest.ResponseRecorder, requests)
		var wg sync.WaitGroup
		for range requests {
			wg.Add(1)
			go func() {
				defer wg.Done()
				responses <- env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, body, headers)
			}()
		}
		select {
		case <-started:
		case <-time.After(3 * time.Second):
			t.Fatal("winning request never reached provider")
		}
		conflicts := 0
		for range requests - 1 {
			select {
			case rec := <-responses:
				if rec.Code != http.StatusConflict {
					t.Fatalf("losing concurrent request should conflict: %d %s", rec.Code, rec.Body.String())
				}
				conflicts++
			case <-time.After(3 * time.Second):
				t.Fatal("losing requests did not return conflict while winner in progress")
			}
		}
		if conflicts != requests-1 {
			t.Fatalf("got %d conflicts, want %d", conflicts, requests-1)
		}
		close(release)
		wg.Wait()
		winner := <-responses
		if winner.Code != http.StatusOK {
			t.Fatalf("winning request failed: %d %s", winner.Code, winner.Body.String())
		}
		if calls.Load() != 1 || len(usageRows(t, env)) != 1 {
			t.Fatalf("provider/usage duplicated: calls=%d rows=%d", calls.Load(), len(usageRows(t, env)))
		}
	})

	t.Run("same call id on different api keys is independent", func(t *testing.T) {
		upstream, calls := newCountingUpstream(t)
		env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
		firstKey, _ := env.createKey(userAlice, "key-1", 0)
		secondKey, _ := env.createKey(userAlice, "key-2", 0)
		headers := map[string]string{"X-Run-ID": "run-shared", "X-Call-ID": "call-shared"}

		if rec := env.request("POST", "/v1/chat/completions", "Bearer "+firstKey, body, headers); rec.Code != http.StatusOK {
			t.Fatalf("first key failed: %d %s", rec.Code, rec.Body.String())
		}
		if rec := env.request("POST", "/v1/chat/completions", "Bearer "+secondKey, body, headers); rec.Code != http.StatusOK {
			t.Fatalf("second key failed: %d %s", rec.Code, rec.Body.String())
		}
		if calls.Load() != 2 || len(usageRows(t, env)) != 2 {
			t.Fatalf("cross-key calls must be independent: calls=%d rows=%d", calls.Load(), len(usageRows(t, env)))
		}
	})

	t.Run("requests without call id are not deduplicated", func(t *testing.T) {
		upstream, calls := newCountingUpstream(t)
		env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
		apiKey, _ := env.createKey(userAlice, "no-call", 0)
		headers := map[string]string{"X-Run-ID": "run-no-call"}

		for range 2 {
			if rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, body, headers); rec.Code != http.StatusOK {
				t.Fatalf("request failed: %d %s", rec.Code, rec.Body.String())
			}
		}
		if calls.Load() != 2 || len(usageRows(t, env)) != 2 {
			t.Fatalf("requests without call id must both run: calls=%d rows=%d", calls.Load(), len(usageRows(t, env)))
		}
	})
}

func TestCallIDHeaderValidation(t *testing.T) {
	upstream, calls := newCountingUpstream(t)
	env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
	apiKey, _ := env.createKey(userAlice, "header-validation", 0)
	body := `{"model":"test-model","messages":[{"role":"user","content":"hi"}]}`

	for _, header := range []string{"X-Run-ID", "X-Call-ID"} {
		for _, value := range []string{"bad id", "a/b", strings.Repeat("a", 65), "中文", fmt.Sprintf(" %s", "x")} {
			t.Run(header+" "+value, func(t *testing.T) {
				rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, body, map[string]string{header: value})
				if rec.Code != http.StatusBadRequest || !strings.Contains(rec.Body.String(), `"error"`) {
					t.Fatalf("expected 400 OpenAI error, got %d %s", rec.Code, rec.Body.String())
				}
				if rec.Header().Get(header) != "" {
					t.Fatalf("invalid %s must not be echoed: %v", header, rec.Header())
				}
			})
		}
	}
	if calls.Load() != 0 {
		t.Fatalf("invalid headers must not reach provider: %d", calls.Load())
	}
	if keys := env.redis.Keys(); len(keys) != 0 {
		t.Fatalf("invalid headers must not consume rate limit: %v", keys)
	}

	// 错误响应也必须回显合法的关联 ID。
	rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, `{"model":"missing","messages":[]}`,
		map[string]string{"X-Run-ID": "run-error-echo", "X-Call-ID": "call-error-echo"})
	if rec.Code != http.StatusNotFound {
		t.Fatalf("expected 404, got %d %s", rec.Code, rec.Body.String())
	}
	if rec.Header().Get("X-Run-ID") != "run-error-echo" || rec.Header().Get("X-Call-ID") != "call-error-echo" {
		t.Fatalf("error response did not echo call headers: %v", rec.Header())
	}
}

func TestCallHeadersEchoedOnRateLimit(t *testing.T) {
	upstream, _ := newCountingUpstream(t)
	env := newProxyEnv(t, upstream.URL, 1, zap.NewNop())
	apiKey, _ := env.createKey(userAlice, "rate-echo", 0)
	body := `{"model":"test-model","messages":[{"role":"user","content":"hi"}]}`
	headers := map[string]string{"X-Run-ID": "run-rate", "X-Call-ID": "call-rate"}

	if rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, body, headers); rec.Code != http.StatusOK {
		t.Fatalf("first request failed: %d %s", rec.Code, rec.Body.String())
	}
	rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, body, headers)
	if rec.Code != http.StatusTooManyRequests {
		t.Fatalf("expected 429, got %d %s", rec.Code, rec.Body.String())
	}
	if rec.Header().Get("X-Run-ID") != "run-rate" || rec.Header().Get("X-Call-ID") != "call-rate" {
		t.Fatalf("rate limit error must echo call headers: %v", rec.Header())
	}
}
