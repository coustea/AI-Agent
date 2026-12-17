// cached_usage_test.go 验证缓存 Token 归一化的优先级、非法值忽略、截断以及流式/非流式一致性。
package router_test

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/coustea/ModelGate/internal/database"
	"go.uber.org/zap"
)

func TestCachedTokensNormalization(t *testing.T) {
	cases := []struct {
		name   string
		usage  string
		cached int64
	}{
		{
			name:   "standard zero wins over vendor fields",
			usage:  `{"prompt_tokens":10,"completion_tokens":2,"prompt_tokens_details":{"cached_tokens":0},"prompt_cache_hit_tokens":7,"cache_read":7}`,
			cached: 0,
		},
		{
			name:   "invalid standard falls back to input details",
			usage:  `{"prompt_tokens":10,"completion_tokens":2,"prompt_tokens_details":{"cached_tokens":-1},"input_tokens_details":{"cached_tokens":4},"prompt_cache_hit_tokens":9}`,
			cached: 4,
		},
		{
			name:   "input details precedes prompt cache hit",
			usage:  `{"prompt_tokens":10,"completion_tokens":2,"input_tokens_details":{"cached_tokens":3},"prompt_cache_hit_tokens":5,"cache_read_input_tokens":6,"cache_read":7}`,
			cached: 3,
		},
		{
			name:   "prompt cache hit precedes read input",
			usage:  `{"prompt_tokens":10,"completion_tokens":2,"prompt_cache_hit_tokens":5,"cache_read_input_tokens":6,"cache_read":7}`,
			cached: 5,
		},
		{
			name:   "cache read input precedes cache read",
			usage:  `{"prompt_tokens":10,"completion_tokens":2,"cache_read_input_tokens":2,"cache_read":7}`,
			cached: 2,
		},
		{
			name:   "cache read fallback",
			usage:  `{"prompt_tokens":10,"completion_tokens":2,"cache_read":2}`,
			cached: 2,
		},
		{
			name:   "invalid cache fields ignored without failing call",
			usage:  `{"prompt_tokens":10,"completion_tokens":2,"prompt_tokens_details":{"cached_tokens":"5"},"input_tokens_details":{"cached_tokens":true},"prompt_cache_hit_tokens":-3,"cache_read_input_tokens":4.5,"cache_read":2}`,
			cached: 2,
		},
		{
			name:   "no cache fields defaults to zero",
			usage:  `{"prompt_tokens":10,"completion_tokens":2}`,
			cached: 0,
		},
		{
			name:   "cached tokens clamped to input tokens",
			usage:  `{"prompt_tokens":4,"completion_tokens":2,"prompt_tokens_details":{"cached_tokens":9}}`,
			cached: 4,
		},
		{
			name:   "vendor cache fields are never summed",
			usage:  `{"prompt_tokens":10,"completion_tokens":2,"prompt_cache_hit_tokens":3,"cache_read_input_tokens":4,"cache_read":5}`,
			cached: 3,
		},
		{
			name:   "boolean standard ignored falls back to cache read",
			usage:  `{"prompt_tokens":10,"completion_tokens":2,"prompt_tokens_details":{"cached_tokens":false},"cache_read":6}`,
			cached: 6,
		},
		{
			name:   "float standard ignored falls back to cache read",
			usage:  `{"prompt_tokens":10,"completion_tokens":2,"prompt_tokens_details":{"cached_tokens":3.5},"cache_read":6}`,
			cached: 6,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "application/json")
				_, _ = io.WriteString(w, fmt.Sprintf(`{
					"id":"chatcmpl-cache","object":"chat.completion","model":"test-model",
					"choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],
					"usage":%s
				}`, tc.usage))
			}))
			defer upstream.Close()
			env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
			apiKey, keyID := env.createKey(userAlice, "cached", 0)

			rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey,
				`{"model":"test-model","messages":[{"role":"user","content":"hi"}]}`, nil)
			if rec.Code != http.StatusOK {
				t.Fatalf("chat failed: %d %s", rec.Code, rec.Body.String())
			}
			var body map[string]json.RawMessage
			if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil {
				t.Fatal(err)
			}
			var usage map[string]any
			if err := json.Unmarshal(body["usage"], &usage); err != nil {
				t.Fatal(err)
			}
			details, _ := usage["prompt_tokens_details"].(map[string]any)
			if details == nil || details["cached_tokens"] != float64(tc.cached) {
				t.Fatalf("unexpected normalized cached tokens: %+v", usage)
			}
			rows := usageRows(t, env)
			if len(rows) != 1 {
				t.Fatalf("expected 1 usage record, got %d", len(rows))
			}
			row := rows[0]
			if row.Status != database.UsageStatusCompleted || row.UsageSource != database.UsageSourceProvider ||
				row.CachedTokens != tc.cached || row.APIKeyID != keyID ||
				row.InputTokens != int64(usage["prompt_tokens"].(float64)) ||
				row.OutputTokens != int64(usage["completion_tokens"].(float64)) ||
				row.TotalTokens != int64(usage["total_tokens"].(float64)) {
				t.Fatalf("record does not match normalized usage: %+v usage=%+v", row, usage)
			}
		})
	}
}

func TestStreamCachedTokensNormalization(t *testing.T) {
	const usageChunk = `{"prompt_tokens":10,"completion_tokens":2,"prompt_tokens_details":{"cached_tokens":-1},"prompt_cache_hit_tokens":3,"cache_read_input_tokens":5}`
	upstreamBody := "data: {\"id\":\"s1\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"test-model\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"hi\"},\"finish_reason\":\"stop\"}]}\n\n" +
		"data: {\"id\":\"s1\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"test-model\",\"choices\":[],\"usage\":" + usageChunk + "}\n\n" +
		"data: [DONE]\n\n"
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = io.WriteString(w, upstreamBody)
	}))
	defer upstream.Close()
	env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
	apiKey, _ := env.createKey(userAlice, "stream-cached", 0)

	rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey,
		`{"model":"test-model","stream":true,"messages":[{"role":"user","content":"hi"}]}`, nil)
	if rec.Code != http.StatusOK {
		t.Fatalf("stream failed: %d %s", rec.Code, rec.Body.String())
	}
	if rec.Body.String() != upstreamBody {
		t.Fatalf("SSE data must be forwarded byte-for-byte: %s", rec.Body.String())
	}
	rows := usageRows(t, env)
	if len(rows) != 1 || rows[0].Status != database.UsageStatusCompleted ||
		rows[0].CachedTokens != 3 || rows[0].UsageSource != database.UsageSourceProvider || !rows[0].Streaming {
		t.Fatalf("unexpected stream record: %+v", rows)
	}
}
