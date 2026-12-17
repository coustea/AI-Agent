package router_test

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/coustea/ModelGate/internal/database"
	"go.uber.org/zap"
)

func TestTokenizeAndModelSpecEndpoints(t *testing.T) {
	env := newTestEnv(t, 1, nil, zap.NewNop())
	apiKey, _ := env.createKey(userAlice, "token", 0)
	auth := "Bearer " + apiKey

	rec := env.request("GET", "/v1/models/spec?model=test-model", auth, "", nil)
	if rec.Code != http.StatusOK {
		t.Fatalf("model spec failed: %d %s", rec.Code, rec.Body.String())
	}
	var spec struct {
		Model           string `json:"model"`
		ContextWindow   int    `json:"context_window"`
		MaxOutputTokens int    `json:"max_output_tokens"`
		InputBudget     int    `json:"input_budget"`
		Tokenizer       string `json:"tokenizer"`
		SupportsVision  bool   `json:"supports_vision"`
		SupportsTools   bool   `json:"supports_tools"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &spec); err != nil {
		t.Fatal(err)
	}
	if spec.Model != "test-model" || spec.ContextWindow != 100000 || spec.MaxOutputTokens != 4096 ||
		spec.InputBudget != 90904 || spec.Tokenizer != "heuristic" || !spec.SupportsVision || !spec.SupportsTools {
		t.Fatalf("unexpected spec response: %+v", spec)
	}
	if rec := env.request("GET", "/v1/models/spec", auth, "", nil); rec.Code != http.StatusBadRequest {
		t.Fatalf("missing model spec query: %d %s", rec.Code, rec.Body.String())
	}
	if rec := env.request("GET", "/v1/models/spec?model=missing", auth, "", nil); rec.Code != http.StatusNotFound {
		t.Fatalf("unknown model spec: %d %s", rec.Code, rec.Body.String())
	}
	if rec := env.request("GET", "/v1/models/spec?model=test-model", "", "", nil); rec.Code != http.StatusUnauthorized {
		t.Fatalf("model spec without API key: %d %s", rec.Code, rec.Body.String())
	}

	body := `{
		"model":"test-model",
		"messages":[
			{"role":"system","content":"你是一个 AI 助手"},
			{"role":"user","content":"解释 Go GMP 调度模型"}
		],
		"tools":[{"type":"function","function":{"name":"lookup","description":"查询","parameters":{"type":"object","properties":{"q":{"type":"string"}}}}}]
	}`
	rec = env.request("POST", "/v1/tokenize", auth, body, nil)
	if rec.Code != http.StatusOK {
		t.Fatalf("tokenize failed: %d %s", rec.Code, rec.Body.String())
	}
	var result struct {
		Model            string         `json:"model"`
		InputTokens      int            `json:"input_tokens"`
		ContextWindow    int            `json:"context_window"`
		MaxOutputTokens  int            `json:"max_output_tokens"`
		InputBudget      int            `json:"input_budget"`
		Tokenizer        string         `json:"tokenizer"`
		Estimated        bool           `json:"estimated"`
		EstimationMethod string         `json:"estimation_method"`
		MessageTokens    []int          `json:"message_tokens"`
		ToolTokens       int            `json:"tool_tokens"`
		Media            map[string]any `json:"media"`
		Breakdown        map[string]int `json:"breakdown"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &result); err != nil {
		t.Fatal(err)
	}
	if result.Model != "test-model" || result.ContextWindow != 100000 || result.MaxOutputTokens != 4096 ||
		result.InputBudget != 90904 || result.Tokenizer != "heuristic" || !result.Estimated || result.EstimationMethod != "heuristic" {
		t.Fatalf("unexpected tokenize response: %+v", result)
	}
	if len(result.MessageTokens) != 2 || result.ToolTokens <= 0 ||
		result.InputTokens != result.MessageTokens[0]+result.MessageTokens[1]+result.ToolTokens {
		t.Fatalf("unexpected token breakdown: %+v", result)
	}
	// breakdown 必须覆盖六个固定桶，且总量与 input_tokens 一致，tools 等于 tool_tokens。
	sum := 0
	for _, key := range []string{"system", "tools", "summary", "user", "assistant", "tool_results"} {
		value, ok := result.Breakdown[key]
		if !ok || value < 0 {
			t.Fatalf("breakdown missing key %q: %+v", key, result.Breakdown)
		}
		sum += value
	}
	if len(result.Breakdown) != 6 || sum != result.InputTokens || result.Breakdown["tools"] != result.ToolTokens ||
		result.Breakdown["system"] != result.MessageTokens[0] || result.Breakdown["user"] != result.MessageTokens[1] {
		t.Fatalf("unexpected breakdown: %+v", result.Breakdown)
	}
	if len(env.redis.Keys()) != 0 {
		t.Fatalf("tokenize should not consume model rate limit: %v", env.redis.Keys())
	}

	cases := []struct {
		name, url, body string
		status          int
		contains        string
	}{
		{"malformed json", "/v1/tokenize", `{bad`, http.StatusBadRequest, "invalid request body"},
		{"missing model", "/v1/tokenize", `{"messages":[]}`, http.StatusBadRequest, "model is required"},
		{"unknown model", "/v1/tokenize", `{"model":"missing","messages":[]}`, http.StatusNotFound, "model not found"},
		{"unsupported tokenizer", "/v1/tokenize", `{"model":"bad-tokenizer","messages":[{"role":"user","content":"x"}]}`, http.StatusUnprocessableEntity, "tokenizer is not supported"},
		{"unsupported media", "/v1/tokenize", `{"model":"a-model","messages":[{"role":"user","content":[{"type":"image_url","image_url":{"url":"x"}}]}]}`, http.StatusUnprocessableEntity, "media input not supported"},
		{"invalid category", "/v1/tokenize", `{"model":"a-model","messages":[{"role":"user","content":"x","category":"system"}]}`, http.StatusBadRequest, "invalid message category"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			rec := env.request("POST", tc.url, auth, tc.body, nil)
			if rec.Code != tc.status || !strings.Contains(rec.Body.String(), tc.contains) {
				t.Fatalf("got %d %s, want %d containing %q", rec.Code, rec.Body.String(), tc.status, tc.contains)
			}
			var errBody struct {
				Error struct {
					Message string `json:"message"`
					Type    string `json:"type"`
				} `json:"error"`
			}
			if err := json.Unmarshal(rec.Body.Bytes(), &errBody); err != nil || errBody.Error.Message == "" {
				t.Fatalf("expected OpenAI error body, got %s", rec.Body.String())
			}
		})
	}
	if rec := env.request("POST", "/v1/tokenize", "", body, nil); rec.Code != http.StatusUnauthorized {
		t.Fatalf("tokenize without key: %d %s", rec.Code, rec.Body.String())
	}
}

// TestModelsListEndpoint 验证前端可读取的模型/provider 目录，且不可用模型与
// Provider 私有连接配置都不会泄漏到响应中。
func TestModelsListEndpoint(t *testing.T) {
	env := newTestEnv(t, 60, nil, zap.NewNop())
	apiKey, _ := env.createKey(userAlice, "models-list", 0)
	rec := env.request("GET", "/v1/models", "Bearer "+apiKey, "", nil)
	if rec.Code != http.StatusOK {
		t.Fatalf("list models failed: %d %s", rec.Code, rec.Body.String())
	}
	var body struct {
		Models []struct {
			Model            string `json:"model"`
			Provider         string `json:"provider"`
			ContextWindow    int    `json:"context_window"`
			MaxOutputTokens  int    `json:"max_output_tokens"`
			InputBudget      int    `json:"input_budget"`
			SupportsVision   bool   `json:"supports_vision"`
			SupportsTools    bool   `json:"supports_tools"`
			SupportsThinking bool   `json:"supports_thinking"`
		} `json:"models"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil {
		t.Fatal(err)
	}
	wantOrder := []string{"a-model", "small-model", "test-model", "thinking-model"}
	if len(body.Models) != len(wantOrder) {
		t.Fatalf("unexpected model list: %d %s", len(body.Models), rec.Body.String())
	}
	for i, want := range wantOrder {
		if body.Models[i].Model != want || body.Models[i].Provider == "" {
			t.Fatalf("model[%d] mismatch: %+v", i, body.Models[i])
		}
	}
	if body.Models[0].Provider != "a" || body.Models[1].Provider != "test" ||
		body.Models[2].ContextWindow != 100000 || body.Models[2].MaxOutputTokens != 4096 ||
		body.Models[2].InputBudget != 90904 || !body.Models[2].SupportsVision ||
		!body.Models[2].SupportsTools || body.Models[2].SupportsThinking {
		t.Fatalf("unexpected model capability summary: %+v", body.Models)
	}
	if strings.Contains(rec.Body.String(), "bad-tokenizer") || strings.Contains(rec.Body.String(), "base_url") ||
		strings.Contains(rec.Body.String(), "api_key") || strings.Contains(rec.Body.String(), "upstream-secret") {
		t.Fatalf("model list exposed unavailable/private data: %s", rec.Body.String())
	}
	if len(env.redis.Keys()) != 0 {
		t.Fatalf("model list must not consume model rate limit: %v", env.redis.Keys())
	}
	if missing := env.request("GET", "/v1/models", "", "", nil); missing.Code != http.StatusUnauthorized ||
		!strings.Contains(missing.Body.String(), `"error"`) {
		t.Fatalf("model list must require API key with OpenAI error: %d %s", missing.Code, missing.Body.String())
	}
}

func usageRows(t *testing.T, env *testEnv) []database.UsageRecord {
	t.Helper()
	var rows []database.UsageRecord
	if err := env.db.Order("id ASC").Find(&rows).Error; err != nil {
		t.Fatal(err)
	}
	return rows
}

func TestNonStreamUsageProviderAndEstimated(t *testing.T) {
	t.Run("provider usage is normalized", func(t *testing.T) {
		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			raw, _ := io.ReadAll(r.Body)
			var payload map[string]json.RawMessage
			_ = json.Unmarshal(raw, &payload)
			if string(payload["max_tokens"]) != "4096" {
				t.Errorf("max_tokens not injected: %s", raw)
			}
			w.Header().Set("Content-Type", "application/json")
			_, _ = io.WriteString(w, `{
				"id":"chatcmpl-1","object":"chat.completion","model":"test-model",
				"choices":[{"index":0,"message":{"role":"assistant","content":"hi"},"finish_reason":"stop"}],
				"usage":{"input_tokens":11,"output_tokens":7,"prompt_tokens_details":{"cached_tokens":3},"completion_tokens_details":{"reasoning_tokens":2}}
			}`)
		}))
		defer upstream.Close()
		env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
		apiKey, keyID := env.createKey(userAlice, "provider-usage", 0)
		rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey,
			`{"model":"test-model","messages":[{"role":"user","content":"hello"}]}`, nil)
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
		if usage["prompt_tokens"] != float64(11) || usage["completion_tokens"] != float64(7) ||
			usage["total_tokens"] != float64(18) || usage["usage_source"] != "provider" {
			t.Fatalf("unexpected normalized usage: %+v", usage)
		}
		details, _ := usage["prompt_tokens_details"].(map[string]any)
		if details == nil || details["cached_tokens"] != float64(3) {
			t.Fatalf("provider cached details lost: %+v", usage)
		}
		if usage["reasoning_tokens"] != float64(2) {
			t.Fatalf("provider reasoning tokens lost: %+v", usage)
		}
		rows := usageRows(t, env)
		if len(rows) != 1 {
			t.Fatalf("expected 1 usage record, got %d", len(rows))
		}
		row := rows[0]
		if row.RequestID == "" || row.UserID != userAlice || row.APIKeyID != keyID ||
			row.Model != "test-model" || row.Provider != "test" ||
			row.InputTokens != 11 || row.OutputTokens != 7 || row.TotalTokens != 18 ||
			row.CachedTokens != 3 || row.ReasoningTokens != 2 || row.UsageSource != "provider" ||
			row.Status != database.UsageStatusCompleted || row.Streaming {
			t.Fatalf("unexpected usage record: %+v", row)
		}
	})

	t.Run("missing usage is estimated explicitly", func(t *testing.T) {
		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			_, _ = io.WriteString(w, `{
				"id":"chatcmpl-2","object":"chat.completion","model":"test-model",
				"choices":[{"index":0,"message":{"role":"assistant","content":"estimated answer"},"finish_reason":"stop"}]
			}`)
		}))
		defer upstream.Close()
		env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
		apiKey, _ := env.createKey(userAlice, "estimated-usage", 0)
		rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey,
			`{"model":"test-model","messages":[{"role":"user","content":"hello world"}]}`, nil)
		if rec.Code != http.StatusOK {
			t.Fatalf("chat failed: %d %s", rec.Code, rec.Body.String())
		}
		var body map[string]json.RawMessage
		_ = json.Unmarshal(rec.Body.Bytes(), &body)
		var usage map[string]any
		if err := json.Unmarshal(body["usage"], &usage); err != nil {
			t.Fatal(err)
		}
		if usage["usage_source"] != "estimated" || usage["estimation_method"] != "heuristic" {
			t.Fatalf("estimated usage not marked: %+v", usage)
		}
		input := int(usage["prompt_tokens"].(float64))
		output := int(usage["completion_tokens"].(float64))
		if input <= 0 || output <= 0 || int(usage["total_tokens"].(float64)) != input+output {
			t.Fatalf("unexpected estimated counts: %+v", usage)
		}
		details, _ := usage["prompt_tokens_details"].(map[string]any)
		if details == nil || details["cached_tokens"] != float64(0) {
			t.Fatalf("estimated usage must expose zero cached tokens: %+v", usage)
		}
		rows := usageRows(t, env)
		if len(rows) != 1 || rows[0].UsageSource != "estimated" || rows[0].Status != database.UsageStatusCompleted ||
			rows[0].InputTokens != int64(input) || rows[0].OutputTokens != int64(output) ||
			rows[0].TotalTokens != int64(input+output) || rows[0].CachedTokens != 0 {
			t.Fatalf("unexpected estimated usage record: %+v", rows)
		}
	})
}

func TestChatModelAndTokenLimitErrors(t *testing.T) {
	env := newProxyEnv(t, "http://127.0.0.1:1", 60, zap.NewNop())
	apiKey, _ := env.createKey(userAlice, "errors", 0)
	for _, tc := range []struct {
		name, body string
		status     int
		contains   string
	}{
		{"malformed body", `{bad`, http.StatusBadRequest, "invalid request body"},
		{"missing model", `{}`, http.StatusBadRequest, "model is required"},
		{"unknown model", `{"model":"missing"}`, http.StatusNotFound, "model not found"},
		{"max_tokens above model limit", `{"model":"test-model","messages":[{"role":"user","content":"hi"}],"max_tokens":9000}`, http.StatusBadRequest, "exceeds model max_output_tokens"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, tc.body, nil)
			if rec.Code != tc.status || !strings.Contains(rec.Body.String(), tc.contains) {
				t.Fatalf("got %d %s", rec.Code, rec.Body.String())
			}
		})
	}
}

func TestChatPreservesSmallerMaxCompletionTokens(t *testing.T) {
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var payload map[string]json.RawMessage
		_ = json.NewDecoder(r.Body).Decode(&payload)
		if string(payload["max_completion_tokens"]) != "100" {
			t.Errorf("max_completion_tokens changed: %s", payload["max_completion_tokens"])
		}
		if _, ok := payload["max_tokens"]; ok {
			t.Errorf("max_tokens should not be added when max_completion_tokens exists")
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"choices":[{"message":{"role":"assistant","content":"ok"}}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`)
	}))
	defer upstream.Close()
	env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
	apiKey, _ := env.createKey(userAlice, "completion-limit", 0)
	rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey,
		`{"model":"test-model","messages":[{"role":"user","content":"hi"}],"max_completion_tokens":100}`, nil)
	if rec.Code != http.StatusOK {
		t.Fatalf("chat failed: %d %s", rec.Code, rec.Body.String())
	}
}

func TestStreamUsageProviderAndEstimated(t *testing.T) {
	t.Run("provider usage frame is forwarded byte-for-byte", func(t *testing.T) {
		var sawIncludeUsage bool
		const upstreamBody = "data: {\"id\":\"s1\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"test-model\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"hel\"},\"finish_reason\":null}]}\n\n" +
			"data: {\"id\":\"s1\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"test-model\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"lo\"},\"finish_reason\":\"stop\"}]}\n\n" +
			"data: {\"id\":\"s1\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"test-model\",\"choices\":[],\"usage\":{\"prompt_tokens\":10,\"completion_tokens\":5,\"total_tokens\":15}}\n\n" +
			"data: [DONE]\n\n"
		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			var payload struct {
				StreamOptions struct {
					IncludeUsage bool `json:"include_usage"`
				} `json:"stream_options"`
			}
			_ = json.NewDecoder(r.Body).Decode(&payload)
			sawIncludeUsage = payload.StreamOptions.IncludeUsage
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = io.WriteString(w, upstreamBody)
		}))
		defer upstream.Close()
		env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
		apiKey, _ := env.createKey(userAlice, "stream-provider", 0)
		rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey,
			`{"model":"test-model","stream":true,"messages":[{"role":"user","content":"hi"}]}`, nil)
		if rec.Code != http.StatusOK {
			t.Fatalf("stream failed: %d %s", rec.Code, rec.Body.String())
		}
		if !sawIncludeUsage {
			t.Fatal("stream_options.include_usage was not injected")
		}
		body := rec.Body.String()
		if body != upstreamBody || strings.Contains(body, `"usage_source"`) {
			t.Fatalf("SSE data was modified instead of forwarded raw: %q", body)
		}
		rows := usageRows(t, env)
		if len(rows) != 1 || rows[0].UsageSource != "provider" || rows[0].Status != database.UsageStatusCompleted || !rows[0].Streaming ||
			rows[0].InputTokens != 10 || rows[0].OutputTokens != 5 || rows[0].TotalTokens != 15 {
			t.Fatalf("unexpected stream usage record: %+v", rows)
		}
	})

	t.Run("missing usage is not injected; estimated usage is persisted after a clean stream", func(t *testing.T) {
		const upstreamBody = "data: {\"id\":\"s2\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"test-model\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"hello stream\"},\"finish_reason\":\"stop\"}]}\n\n" +
			"data: [DONE]\n\n"
		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = io.WriteString(w, upstreamBody)
		}))
		defer upstream.Close()
		env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
		apiKey, _ := env.createKey(userAlice, "stream-estimated", 0)
		rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey,
			`{"model":"test-model","stream":true,"messages":[{"role":"user","content":"hi"}]}`, nil)
		if rec.Code != http.StatusOK {
			t.Fatalf("stream failed: %d %s", rec.Code, rec.Body.String())
		}
		body := rec.Body.String()
		if body != upstreamBody || strings.Contains(body, `"usage"`) {
			t.Fatalf("stream frames changed or estimated usage was injected: %s", body)
		}
		rows := usageRows(t, env)
		if len(rows) != 1 || rows[0].UsageSource != "estimated" || rows[0].Status != database.UsageStatusCompleted ||
			rows[0].InputTokens <= 0 || rows[0].OutputTokens <= 0 {
			t.Fatalf("unexpected estimated stream usage record: %+v", rows)
		}
	})

	t.Run("upstream ends without done still records estimated usage", func(t *testing.T) {
		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = io.WriteString(w, "data: {\"id\":\"s3\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"test-model\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"partial\"},\"finish_reason\":null}]}\n\n")
		}))
		defer upstream.Close()
		env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
		apiKey, _ := env.createKey(userAlice, "stream-interrupted", 0)
		rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey,
			`{"model":"test-model","stream":true,"messages":[{"role":"user","content":"hi"}]}`, nil)
		if rec.Code != http.StatusOK {
			t.Fatalf("stream failed: %d %s", rec.Code, rec.Body.String())
		}
		rows := usageRows(t, env)
		if len(rows) != 1 || rows[0].UsageSource != "estimated" || rows[0].Status != database.UsageStatusCompleted || rows[0].OutputTokens <= 0 {
			t.Fatalf("interrupted stream usage not recorded: %+v", rows)
		}
	})
}

func TestUsageConcurrentWrites(t *testing.T) {
	const requests = 30
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{
			"id":"c","object":"chat.completion","model":"test-model",
			"choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],
			"usage":{"prompt_tokens":10,"completion_tokens":4,"total_tokens":14}
		}`)
	}))
	defer upstream.Close()
	env := newProxyEnv(t, upstream.URL, 1000, zap.NewNop())
	apiKey, _ := env.createKey(userAlice, "concurrent-usage", 0)

	var wg sync.WaitGroup
	for i := range requests {
		wg.Add(1)
		go func(index int) {
			defer wg.Done()
			payload := fmt.Sprintf(`{"model":"test-model","messages":[{"role":"user","content":"request %d"}]}`, index)
			rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, payload, nil)
			if rec.Code != http.StatusOK {
				t.Errorf("request %d failed: %d %s", index, rec.Code, rec.Body.String())
			}
		}(i)
	}
	wg.Wait()
	rows := usageRows(t, env)
	if len(rows) != requests {
		t.Fatalf("got %d usage records, want %d", len(rows), requests)
	}
	requestIDs := make(map[string]struct{}, requests)
	for _, row := range rows {
		if row.UsageSource != "provider" || row.InputTokens != 10 || row.OutputTokens != 4 || row.TotalTokens != 14 {
			t.Fatalf("unexpected concurrent record: %+v", row)
		}
		requestIDs[row.RequestID] = struct{}{}
	}
	if len(requestIDs) != requests {
		t.Fatalf("request IDs were not unique: %d unique of %d", len(requestIDs), requests)
	}
	if _, err := env.redis.Get("ratelimit:user:" + userAlice); err != nil {
		t.Fatalf("rate limit did not count concurrent requests: %v", err)
	}
	_ = time.Now()
}

func TestRunUsageIsImmediatelyVisibleAndScopedToKey(t *testing.T) {
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("X-Run-ID") != "" {
			t.Error("forwarded internal run header")
		}
		var req map[string]any
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
			t.Error(err)
			return
		}
		if _, ok := req["modelgate_thinking"]; ok {
			t.Error("forwarded gateway thinking switch")
		}
		w.Header().Set("Content-Type", "application/json")
		if req["seed"] == float64(2) {
			w.WriteHeader(503)
			return
		}
		fields := map[string]any{"choices": []any{map[string]any{"message": map[string]string{"content": "answer"}}}}
		if req["seed"] == float64(1) {
			fields["usage"] = map[string]any{"prompt_tokens": 11, "completion_tokens": 7, "prompt_tokens_details": map[string]int{"cached_tokens": 3}}
		}
		json.NewEncoder(w).Encode(fields)
	}))
	defer upstream.Close()
	env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
	owner, _ := env.createKey(userAlice, "owner", 0)
	other, _ := env.createKey(userAlice, "other", 0)
	for seed := range 3 {
		body := fmt.Sprintf(`{"model":"test-model","seed":%d,"messages":[{"role":"user","content":"hi"}]}`, seed)
		rec := env.request("POST", "/v1/chat/completions", "Bearer "+owner, body, map[string]string{"X-Run-ID": "test-run"})
		if seed < 2 && rec.Code != 200 || seed == 2 && rec.Code != 503 {
			t.Fatal(rec.Code, rec.Body.String())
		}
	}
	for _, key := range []string{owner, other} {
		rec := env.request("GET", "/v1/usage/runs/test-run", "Bearer "+key, "", nil)
		var summary map[string]any
		if rec.Code != 200 || json.Unmarshal(rec.Body.Bytes(), &summary) != nil {
			t.Fatal(rec.Code, rec.Body.String())
		}
		if key == other {
			if summary["model_calls"] != float64(0) || summary["total_tokens"] != nil {
				t.Fatal(summary)
			}
		} else if summary["complete"] != false || summary["model_calls"] != float64(3) || summary["usage_source"] != "mixed" || summary["cached_tokens"] != float64(3) || summary["total_tokens"].(float64) <= 18 {
			t.Fatal(summary)
		}
	}
}
