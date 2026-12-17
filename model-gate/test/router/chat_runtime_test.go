// chat_runtime_test.go 验证 Chat 入口的预算保护与统一思考参数转换。
package router_test

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"go.uber.org/zap"
)

// TestChatRejectsInputOverBudget 验证超过 input_budget 的请求在调用上游前被拒绝。
func TestChatRejectsInputOverBudget(t *testing.T) {
	var called atomic.Bool
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		called.Store(true)
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"choices":[]}`)
	}))
	defer upstream.Close()
	env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
	apiKey, _ := env.createKey(userAlice, "budget", 0)
	body := fmt.Sprintf(`{"model":"small-model","messages":[{"role":"user","content":"%s"}]}`, strings.Repeat("x", 4000))
	rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, body, map[string]string{"X-Run-ID": "run-budget"})
	if rec.Code != http.StatusBadRequest || !strings.Contains(rec.Body.String(), "exceed input budget") {
		t.Fatalf("unexpected budget response: %d %s", rec.Code, rec.Body.String())
	}
	if called.Load() {
		t.Fatal("over-budget request reached upstream")
	}
	if rows := usageRows(t, env); len(rows) != 0 {
		t.Fatalf("rejected budget request created usage rows: %+v", rows)
	}
}

// TestChatUsesModelProfileThinking 验证 reasoning_effort 按模型声明的 profile 转换。
func TestChatUsesModelProfileThinking(t *testing.T) {
	for _, tc := range []struct {
		name       string
		effort     string
		wantEffort string
		wantEnable bool
	}{
		{"enabled", "high", `"high"`, true},
		{"disabled", "none", `"none"`, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var forwarded map[string]json.RawMessage
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				body, _ := io.ReadAll(r.Body)
				_ = json.Unmarshal(body, &forwarded)
				w.Header().Set("Content-Type", "application/json")
				_, _ = io.WriteString(w, `{"id":"x","choices":[{"message":{"role":"assistant","content":"ok"}}],"usage":{"prompt_tokens":1,"completion_tokens":1}}`)
			}))
			defer upstream.Close()
			env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
			apiKey, _ := env.createKey(userAlice, "thinking", 0)
			rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey,
				fmt.Sprintf(`{"model":"thinking-model","messages":[{"role":"user","content":"hi"}],"reasoning_effort":%q}`, tc.effort), nil)
			if rec.Code != http.StatusOK {
				t.Fatalf("chat failed: %d %s", rec.Code, rec.Body.String())
			}
			if string(forwarded["model"]) != `"upstream-thinking"` {
				t.Fatalf("upstream model = %s", forwarded["model"])
			}
			if _, ok := forwarded["modelgate_thinking"]; ok {
				t.Fatal("legacy thinking switch forwarded")
			}
			var kwargs map[string]any
			_ = json.Unmarshal(forwarded["chat_template_kwargs"], &kwargs)
			if kwargs["enable_thinking"] != tc.wantEnable || string(forwarded["reasoning_effort"]) != tc.wantEffort {
				t.Fatalf("unexpected adapted thinking fields: kwargs=%v effort=%s", kwargs, forwarded["reasoning_effort"])
			}
		})
	}

	t.Run("unsupported effort rejected", func(t *testing.T) {
		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			t.Error("unsupported effort reached upstream")
			w.WriteHeader(http.StatusOK)
		}))
		defer upstream.Close()
		env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
		apiKey, _ := env.createKey(userAlice, "bad-effort", 0)
		for _, modelName := range []string{"thinking-model", "test-model"} {
			rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey,
				fmt.Sprintf(`{"model":%q,"messages":[{"role":"user","content":"hi"}],"reasoning_effort":"xhigh"}`, modelName), nil)
			if rec.Code != http.StatusBadRequest {
				t.Fatalf("%s unexpected status: %d %s", modelName, rec.Code, rec.Body.String())
			}
		}
	})
}
