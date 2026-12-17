// relay_request_test.go 验证转发前的模型名规范化与 stream 类型校验。
package router_test

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"go.uber.org/zap"
)

// TestForwardedModelIsNormalized 验证带首尾空白的模型名在路由、转发和 Usage 记录中保持一致。
func TestForwardedModelIsNormalized(t *testing.T) {
	var forwardedModel string
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, err := io.ReadAll(r.Body)
		if err != nil {
			t.Error(err)
		}
		var payload map[string]json.RawMessage
		if err := json.Unmarshal(body, &payload); err != nil {
			t.Errorf("request body is not JSON: %s", body)
		} else {
			forwardedModel = string(payload["model"])
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"id":"chatcmpl-normalize","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}]}`)
	}))
	defer upstream.Close()

	env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
	apiKey, _ := env.createKey(userAlice, "model-normalize", 0)
	req := httptest.NewRequestWithContext(t.Context(), "POST", "/v1/chat/completions", strings.NewReader(`{"model":"  test-model  ","messages":[{"role":"user","content":"hello"}]}`))
	req.Header.Set("Authorization", "Bearer "+apiKey)
	req.Header.Set("X-Run-ID", "run-normalize")
	req.Header.Set("X-Call-ID", "call-normalize")
	rec := httptest.NewRecorder()
	env.engine.ServeHTTP(rec, req)

	if rec.Code != http.StatusOK {
		t.Fatalf("unexpected status: %d %s", rec.Code, rec.Body.String())
	}
	if forwardedModel != `"test-model"` {
		t.Fatalf("upstream model = %s, want %q", forwardedModel, "test-model")
	}
	rows := usageRows(t, env)
	if len(rows) != 1 || rows[0].Model != "test-model" {
		t.Fatalf("usage model = %+v, want single row with model test-model", rows)
	}
}

// TestStreamMustBeBoolean 验证 stream 只接受 JSON boolean，非法值在登记和转发前返回 400。
func TestStreamMustBeBoolean(t *testing.T) {
	cases := map[string]string{
		"string": `{"model":"test-model","stream":"true","messages":[{"role":"user","content":"hello"}]}`,
		"null":   `{"model":"test-model","stream":null,"messages":[{"role":"user","content":"hello"}]}`,
		"number": `{"model":"test-model","stream":1,"messages":[{"role":"user","content":"hello"}]}`,
	}
	for name, payload := range cases {
		t.Run(name, func(t *testing.T) {
			upstreamCalled := false
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				upstreamCalled = true
				w.Header().Set("Content-Type", "application/json")
				_, _ = io.WriteString(w, `{"id":"should-not-be-called","choices":[]}`)
			}))
			defer upstream.Close()

			env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
			apiKey, _ := env.createKey(userAlice, "invalid-stream", 0)
			req := httptest.NewRequestWithContext(t.Context(), "POST", "/v1/chat/completions", strings.NewReader(payload))
			req.Header.Set("Authorization", "Bearer "+apiKey)
			req.Header.Set("X-Run-ID", "run-invalid-stream")
			req.Header.Set("X-Call-ID", "call-invalid-stream")
			rec := httptest.NewRecorder()
			env.engine.ServeHTTP(rec, req)

			if rec.Code != http.StatusBadRequest || !strings.Contains(rec.Body.String(), "stream must be boolean") {
				t.Fatalf("unexpected response: %d %s", rec.Code, rec.Body.String())
			}
			if upstreamCalled {
				t.Fatal("invalid stream reached upstream")
			}
			if rows := usageRows(t, env); len(rows) != 0 {
				t.Fatalf("invalid stream registered usage rows: %+v", rows)
			}
		})
	}
}
