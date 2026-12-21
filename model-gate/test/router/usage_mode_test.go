// usage_mode_test.go 验证 X-Usage-Mode: off 公开直通路径不写 Usage/重放记录，
// 同时保留鉴权、模型路由、参数适配与正常请求的计量行为。
package router_test

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"

	"github.com/coustea/ModelGate/internal/model"
	"go.uber.org/zap"
)

// TestUsageModeOffSkipsUsageRecording 验证 X-Usage-Mode: off 请求跳过 Usage 记录，
// 但仍执行鉴权、模型路由、请求适配与上下文头暴露；随后普通请求仍按原路径计量并归一化供应商 Usage。
func TestUsageModeOffSkipsUsageRecording(t *testing.T) {
	// 含 max_output_tokens 与 model 的请求体，用于检验 off 路径仍执行参数适配而非原样转发。
	const body = `{"model":"test-model","max_output_tokens":1024,"messages":[{"role":"user","content":"hi"}]}`

	// 统计上游实际调用次数，确认 off 与普通请求各调用一次。
	var calls atomic.Int32
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		// 上游只应看到配置的 provider 密钥，客户端 API Key 必须被替换。
		if r.Header.Get("Authorization") != "Bearer upstream-secret" {
			t.Errorf("upstream authorization was not replaced: %q", r.Header.Get("Authorization"))
		}
		raw, _ := io.ReadAll(r.Body)
		var forwarded map[string]json.RawMessage
		if err := json.Unmarshal(raw, &forwarded); err != nil {
			t.Errorf("forwarded body is not JSON: %s", raw)
		}
		// off 只跳过计量，模型字段与 max_output_tokens 到 max_tokens 的适配必须保留。
		if string(forwarded["model"]) != `"test-model"` || string(forwarded["max_tokens"]) != "1024" {
			t.Errorf("request adaptation was skipped: %s", raw)
		}
		// 请求体未携带 context_window；转发体由固定白名单构造，不应凭空出现该字段。
		if _, ok := forwarded["context_window"]; ok {
			t.Errorf("context_window leaked upstream: %s", raw)
		}
		// 适配前的 max_output_tokens 字段不能残留在转发体中。
		if _, ok := forwarded["max_output_tokens"]; ok {
			t.Errorf("max_output_tokens leaked upstream: %s", raw)
		}
		w.Header().Set("Content-Type", "application/json")
		// 返回带 usage 的标准响应，供后续普通请求计量。
		_, _ = io.WriteString(w, providerUsageResponse)
	}))
	defer upstream.Close()
	env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
	apiKey, _ := env.createKey(userAlice, "usage-mode-off", 0)

	// 首请求设置 X-Usage-Mode: off 且不提供 Run/Call ID，期待完全跳过计量。
	rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, body,
		map[string]string{"X-Usage-Mode": "off"})
	// 直通成功体应原样返回客户端。
	if rec.Code != http.StatusOK || rec.Body.String() != providerUsageResponse {
		t.Fatalf("non-metered call failed: %d %s", rec.Code, rec.Body.String())
	}
	// 即使不计量，2xx 响应仍须暴露 X-ModelGate-Context 上下文事实头。
	if rec.Header().Get("X-ModelGate-Context") == "" {
		t.Fatal("non-metered 2xx response must still expose X-ModelGate-Context")
	}
	// off 请求确实到达上游且只调用一次。
	if calls.Load() != 1 {
		t.Fatalf("non-metered request upstream calls = %d, want 1", calls.Load())
	}
	// off 路径不得在数据库产生任何 Usage 记录。
	if rows := usageRows(t, env); len(rows) != 0 {
		t.Fatalf("non-metered call must not record usage: %+v", rows)
	}

	// 普通请求仍按原路径计量并归一化 Usage。
	regular := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, body,
		map[string]string{"X-Run-ID": "run-regular", "X-Call-ID": "call-regular"})
	if regular.Code != http.StatusOK {
		t.Fatalf("regular call failed: %d %s", regular.Code, regular.Body.String())
	}
	// 累计上游调用应为 2，说明普通请求也正常转发。
	if calls.Load() != 2 {
		t.Fatalf("regular request upstream calls = %d, want 2", calls.Load())
	}
	rows := usageRows(t, env)
	// 只应新增一条 completed 记录，RunID 绑定普通请求且 Token 归一化为 14。
	if len(rows) != 1 || rows[0].Status != model.UsageStatusCompleted ||
		rows[0].RunID != "run-regular" || rows[0].TotalTokens != 14 {
		t.Fatalf("regular call must still record usage: %+v", rows)
	}
}

// TestUsageModeOffStillAppliesAuthAndModelRouting 验证 X-Usage-Mode: off 不会绕过鉴权或模型路由，
// 未认证与未知模型请求均在到达上游前被拒绝且不写 Usage；仅精确的 off 值跳过计量，其他取值仍按普通请求计量。
func TestUsageModeOffStillAppliesAuthAndModelRouting(t *testing.T) {
	const body = `{"model":"test-model","messages":[{"role":"user","content":"hi"}]}`
	// 使用计数上游；若鉴权或路由错误放行，calls 会立即非零。
	upstream, calls := newCountingUpstream(t)
	env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
	apiKey, _ := env.createKey(userAlice, "usage-mode-routing", 0)

	// 缺失 Authorization 即使带 off 也必须先被鉴权中间件拒绝，off 不是鉴权豁免开关。
	missingAuth := env.request("POST", "/v1/chat/completions", "", body,
		map[string]string{"X-Usage-Mode": "off"})
	if missingAuth.Code != http.StatusUnauthorized {
		t.Fatalf("non-metered request must still require auth: %d %s", missingAuth.Code, missingAuth.Body.String())
	}
	// 合法 Key 请求不存在的模型，应在路由解析阶段返回 404，不得触达上游。
	unknownModel := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey,
		`{"model":"missing-model","messages":[{"role":"user","content":"hi"}]}`,
		map[string]string{"X-Usage-Mode": "off"})
	if unknownModel.Code != http.StatusNotFound {
		t.Fatalf("non-metered request must still resolve model: %d %s", unknownModel.Code, unknownModel.Body.String())
	}
	// 被拒绝的两类请求既不能触达上游，也不能留下 Usage 记录。
	if calls.Load() != 0 {
		t.Fatalf("rejected requests reached upstream: %d", calls.Load())
	}
	if rows := usageRows(t, env); len(rows) != 0 {
		t.Fatalf("rejected requests must not record usage: %+v", rows)
	}

	// 只有 off 跳过计量；其他取值按普通请求正常计量。
	// 使用非法值 invalid，验证实现采用精确等于 "off" 的判断而非任意模式都跳过。
	otherMode := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, body,
		map[string]string{"X-Usage-Mode": "invalid"})
	if otherMode.Code != http.StatusOK {
		t.Fatalf("non-off usage mode failed: %d %s", otherMode.Code, otherMode.Body.String())
	}
	// 非 off 值按普通请求处理：上游调用一次并产生一条 Usage 记录。
	if calls.Load() != 1 || len(usageRows(t, env)) != 1 {
		t.Fatalf("non-off usage mode must be metered: calls=%d rows=%d", calls.Load(), len(usageRows(t, env)))
	}
}

// TestUsageModeOffNormalizesUpstreamErrors 验证关闭计量的直通路径仍把上游非 2xx 归一化为统一错误体。
func TestUsageModeOffNormalizesUpstreamErrors(t *testing.T) {
	// 上游返回 400 与自定义错误体，并附带应被清理的 X-Upstream 头。
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.Header().Set("X-Upstream", "must-not-leak")
		w.WriteHeader(http.StatusBadRequest)
		_, _ = io.WriteString(w, `{"error":{"message":"bad upstream","code":"bad_model"}}`)
	}))
	defer upstream.Close()
	env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
	apiKey, _ := env.createKey(userAlice, "usage-mode-off-error", 0)

	rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey,
		`{"model":"test-model","messages":[{"role":"user","content":"hi"}]}`,
		map[string]string{"X-Usage-Mode": "off"})
	// 统一错误体保留 message/code，并把上游错误类型归一化为 invalid_request_error。
	const want = `{"error":{"message":"bad upstream","type":"invalid_request_error","code":"bad_model"}}`
	if rec.Code != http.StatusBadRequest || rec.Body.String() != want {
		t.Fatalf("upstream error was not normalized: %d %s", rec.Code, rec.Body.String())
	}
	// 上游非 2xx 的响应头不能透传给客户端。
	if rec.Header().Get("X-Upstream") != "" {
		t.Fatalf("upstream error header leaked: %v", rec.Header())
	}
	// 非 2xx 响应不暴露网关上下文事实头，避免错误边界泄露内部信息。
	if rec.Header().Get("X-ModelGate-Context") != "" {
		t.Fatalf("non-2xx response must not expose context facts: %v", rec.Header())
	}
	// off 路径连错误请求也不写 Usage 记录。
	if rows := usageRows(t, env); len(rows) != 0 {
		t.Fatalf("non-metered error must not record usage: %+v", rows)
	}
}
