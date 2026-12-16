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
	env.addUser(userAlice, "alice", database.UserStatusActive)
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
		Tokenizer       string `json:"tokenizer"`
		SupportsVision  bool   `json:"supports_vision"`
		SupportsTools   bool   `json:"supports_tools"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &spec); err != nil {
		t.Fatal(err)
	}
	if spec.Model != "test-model" || spec.ContextWindow != 100000 || spec.MaxOutputTokens != 4096 ||
		spec.Tokenizer != "heuristic" || !spec.SupportsVision || !spec.SupportsTools {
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
		Tokenizer        string         `json:"tokenizer"`
		Estimated        bool           `json:"estimated"`
		EstimationMethod string         `json:"estimation_method"`
		MessageTokens    []int          `json:"message_tokens"`
		ToolTokens       int            `json:"tool_tokens"`
		Media            map[string]any `json:"media"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &result); err != nil {
		t.Fatal(err)
	}
	if result.Model != "test-model" || result.ContextWindow != 100000 || result.MaxOutputTokens != 4096 ||
		result.Tokenizer != "heuristic" || !result.Estimated || result.EstimationMethod != "heuristic" {
		t.Fatalf("unexpected tokenize response: %+v", result)
	}
	if len(result.MessageTokens) != 2 || result.ToolTokens <= 0 ||
		result.InputTokens != result.MessageTokens[0]+result.MessageTokens[1]+result.ToolTokens {
		t.Fatalf("unexpected token breakdown: %+v", result)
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

func usageRows(t *testing.T, env *testEnv) []database.UsageRecord {
	t.Helper()
	env.usage.Close()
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
				t.Errorf("max_tokens not capped: %s", raw)
			}
			w.Header().Set("Content-Type", "application/json")
			_, _ = io.WriteString(w, `{
				"id":"chatcmpl-1","object":"chat.completion","model":"test-model",
				"choices":[{"index":0,"message":{"role":"assistant","content":"hi"},"finish_reason":"stop"}],
				"usage":{"input_tokens":11,"output_tokens":7,"prompt_tokens_details":{"cached_tokens":3}}
			}`)
		}))
		defer upstream.Close()
		env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
		apiKey, keyID := env.createKey(userAlice, "provider-usage", 0)
		rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey,
			`{"model":"test-model","messages":[{"role":"user","content":"hello"}],"max_tokens":9000}`, nil)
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
		if _, ok := usage["prompt_tokens_details"]; !ok {
			t.Fatalf("provider usage details lost: %+v", usage)
		}
		rows := usageRows(t, env)
		if len(rows) != 1 {
			t.Fatalf("expected 1 usage record, got %d", len(rows))
		}
		row := rows[0]
		if row.RequestID == "" || row.UserID != userAlice || row.APIKeyID != keyID ||
			row.Model != "test-model" || row.Provider != "test" ||
			row.InputTokens != 11 || row.OutputTokens != 7 || row.TotalTokens != 18 || row.UsageSource != "provider" {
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
		rows := usageRows(t, env)
		if len(rows) != 1 || rows[0].UsageSource != "estimated" ||
			rows[0].InputTokens != input || rows[0].OutputTokens != output || rows[0].TotalTokens != input+output {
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
	t.Run("provider usage chunk is rewritten", func(t *testing.T) {
		var sawIncludeUsage bool
		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			var payload struct {
				StreamOptions struct {
					IncludeUsage bool `json:"include_usage"`
				} `json:"stream_options"`
			}
			_ = json.NewDecoder(r.Body).Decode(&payload)
			sawIncludeUsage = payload.StreamOptions.IncludeUsage
			w.Header().Set("Content-Type", "text/event-stream")
			flusher := w.(http.Flusher)
			_, _ = io.WriteString(w, "data: {\"id\":\"s1\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"test-model\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"hel\"},\"finish_reason\":null}]}\n\n")
			_, _ = io.WriteString(w, "data: {\"id\":\"s1\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"test-model\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"lo\"},\"finish_reason\":\"stop\"}]}\n\n")
			flusher.Flush()
			_, _ = io.WriteString(w, "data: {\"id\":\"s1\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"test-model\",\"choices\":[],\"usage\":{\"prompt_tokens\":10,\"completion_tokens\":5,\"total_tokens\":15}}\n\n")
			_, _ = io.WriteString(w, "data: [DONE]\n\n")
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
		if strings.Count(body, `"usage"`) != 1 || !strings.Contains(body, `"usage_source":"provider"`) ||
			!strings.HasSuffix(body, "data: [DONE]\n\n") || !strings.Contains(body, `"content":"hel"`) {
			t.Fatalf("unexpected stream body: %s", body)
		}
		rows := usageRows(t, env)
		if len(rows) != 1 || rows[0].UsageSource != "provider" ||
			rows[0].InputTokens != 10 || rows[0].OutputTokens != 5 || rows[0].TotalTokens != 15 {
			t.Fatalf("unexpected stream usage record: %+v", rows)
		}
	})

	t.Run("missing usage chunk is injected before done", func(t *testing.T) {
		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = io.WriteString(w, "data: {\"id\":\"s2\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"test-model\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"hello stream\"},\"finish_reason\":\"stop\"}]}\n\n")
			_, _ = io.WriteString(w, "data: [DONE]\n\n")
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
		doneIndex := strings.Index(body, "data: [DONE]")
		usageIndex := strings.LastIndex(body, `"usage_source":"estimated"`)
		if usageIndex < 0 || usageIndex > doneIndex || !strings.Contains(body, `"choices":[]`) {
			t.Fatalf("estimated usage chunk was not injected before DONE: %s", body)
		}
		rows := usageRows(t, env)
		if len(rows) != 1 || rows[0].UsageSource != "estimated" || rows[0].InputTokens <= 0 || rows[0].OutputTokens <= 0 {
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
		if len(rows) != 1 || rows[0].UsageSource != "estimated" || rows[0].OutputTokens <= 0 {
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
