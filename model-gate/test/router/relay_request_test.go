// relay_request_test.go 验证请求模型名在转发前的规范化：去首尾空白后的模型名在路由匹配、
// 上游转发 JSON 与 Usage 持久化记录三处保持一致。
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
	// 记录上游收到的 model 原始 JSON 值，验证转发前已完成规范化。
	var forwardedModel string
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		// 捕获上游请求体并仅提取 model 原始 JSON 值，避免结构体解析掩盖类型或空白差异。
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
		// 返回最小完成响应且不带 usage，聚焦模型名转发链路。
		_, _ = io.WriteString(w, `{"id":"chatcmpl-normalize","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}]}`)
	}))
	defer upstream.Close()

	// 搭建指向本地上游的代理测试环境，并将限流额度设为 60 避免干扰本次断言。
	env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
	apiKey, _ := env.createKey(userAlice, "model-normalize", 0)
	// 请求模型名带前后各两个空格，测试入口规范化后能匹配 test-model 路由。
	req := httptest.NewRequestWithContext(t.Context(), "POST", "/v1/chat/completions", strings.NewReader(`{"model":"  test-model  ","reasoning":"off","messages":[{"role":"user","content":"hello"}]}`))
	req.Header.Set("Authorization", "Bearer "+apiKey)
	// 附带 Run/Call 关联头以覆盖包含幂等索引的完整 Usage 写入链路。
	req.Header.Set("X-Run-ID", "run-normalize")
	req.Header.Set("X-Call-ID", "call-normalize")
	rec := httptest.NewRecorder()
	// 通过正式路由引擎同步执行请求。
	env.engine.ServeHTTP(rec, req)

	// 规范化后的模型名应匹配 test-model 路由并成功返回 200。
	if rec.Code != http.StatusOK {
		t.Fatalf("unexpected status: %d %s", rec.Code, rec.Body.String())
	}
	// 转发到上游的 model 必须去除首尾空白成为 "test-model"，不能带出原始空白。
	if forwardedModel != `"test-model"` {
		t.Fatalf("upstream model = %s, want %q", forwardedModel, "test-model")
	}
	rows := usageRows(t, env)
	// Usage 记录中的 Model 字段同样保存规范化后的模型名，且仅生成一条记录。
	if len(rows) != 1 || rows[0].Model != "test-model" {
		t.Fatalf("usage model = %+v, want single row with model test-model", rows)
	}
}
