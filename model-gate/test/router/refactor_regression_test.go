// refactor_regression_test.go 覆盖重构回归：公开字段隔离与固定上游路由、有界重放存储与安全响应头、
// 数据库状态不确定性、普通接口与聊天错误协议区分、请求体限制与畸形 JSON、
// 调用关联头入口校验以及 1xx 响应后网关头保留。
package router_test

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/coustea/ModelGate/internal/model"
	"go.uber.org/zap"
	"gorm.io/gorm"
)

// TestChatIgnoresUnknownPublicFieldsAndKeepsFixedRoute 验证未声明字段被请求结构忽略，
// 调用方不能借助额外 JSON 字段覆盖供应商路由或凭据。
func TestChatIgnoresUnknownPublicFieldsAndKeepsFixedRoute(t *testing.T) {
	// 捕获上游收到的请求体与 Authorization，验证额外公开字段不会改变路由或凭据。
	var called atomic.Bool
	var forwarded map[string]json.RawMessage
	var upstreamAuth string
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		called.Store(true)
		upstreamAuth = r.Header.Get("Authorization")
		body, err := io.ReadAll(r.Body)
		if err != nil {
			t.Errorf("read forwarded body: %v", err)
		}
		// 将转发请求体解析为字段映射，便于逐字段确认未知字段是否残留。
		if err := json.Unmarshal(body, &forwarded); err != nil {
			t.Errorf("forwarded body is not JSON: %s", body)
		}
		w.Header().Set("Content-Type", "application/json")
		// 返回带 usage 的标准响应，确保请求走完完整转发与计量链路。
		_, _ = io.WriteString(w, providerUsageResponse)
	}))
	defer upstream.Close()
	// newProxyEnv 将 test provider 的 BaseURL 指向本地上游并固定上游 API Key。
	env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
	apiKey, _ := env.createKey(userAlice, "unknown-fields", 0)
	auth := "Bearer " + apiKey

	// 请求同时注入供应商路由字段、凭据字段、模型能力字段与未知字段，模拟越权覆盖尝试。
	body := `{"model":"test-model","max_output_tokens":512,"context_window":1000,"provider":"nvidia","base_url":"https://evil.example/v1","api_key":"sk-evil","response_format":{"type":"json_object"},"unknown":"x","messages":[{"role":"user","content":"hi"}]}`
	rec := env.request("POST", "/v1/chat/completions", auth, body, map[string]string{"X-Run-ID": "run-ignored"})
	// 未知字段应被忽略而非导致解码失败，合法请求按正常流程返回 200。
	if rec.Code != http.StatusOK {
		t.Fatalf("got %d %s, want 200", rec.Code, rec.Body.String())
	}
	// 必须真正到达上游，排除网关短路成功导致的假阳性。
	if !called.Load() {
		t.Fatal("valid request did not reach the upstream provider")
	}
	// 上游 Authorization 只能来自 provider 配置，不能被请求体中的 api_key 覆盖。
	if upstreamAuth != "Bearer upstream-secret" {
		t.Fatalf("upstream authorization = %q", upstreamAuth)
	}
	// 内部路由、凭据、能力字段及未知字段都不得出现在上游请求体中，防止字段泄漏与路由劫持。
	for _, field := range []string{"provider", "base_url", "api_key", "context_window", "max_output_tokens", "response_format", "unknown"} {
		if _, exists := forwarded[field]; exists {
			t.Fatalf("unknown field %q leaked upstream: %v", field, forwarded)
		}
	}
	// 允许字段 max_output_tokens 仅作为输出上限输入编译为 max_tokens，原字段名不透传。
	if string(forwarded["max_tokens"]) != "512" {
		t.Fatalf("max_output_tokens was not compiled to max_tokens: %v", forwarded)
	}
}

// TestCallIDReplayIsBoundedAndKeepsOnlySafeHeaders 验证重放保留
// 状态码/内容类型/缓存元数据、重新生成请求 ID、
// 绝不保存超限正文，且大正文幂等不会变成另一次调用。
func TestCallIDReplayIsBoundedAndKeepsOnlySafeHeaders(t *testing.T) {
	// 基准非流式请求，显式 temperature 与编译后请求指纹保持一致。
	const body = `{"model":"test-model","temperature":0.2,"messages":[{"role":"user","content":"hi"}]}`

	t.Run("safe response headers are replayed with a fresh request id", func(t *testing.T) {
		var calls atomic.Int32
		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			calls.Add(1)
			// 上游同时返回可重放的缓存头、不可透传的秘密头和会被网关替换的请求 ID。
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

		// 首次请求建立重放快照，并验证上游头透传与网关请求 ID 生成基线。
		first := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, body, headers)
		// 首次响应需保留上游 Cache-Control 头。
		if first.Code != http.StatusOK || first.Header().Get("Cache-Control") != "max-age=7" {
			t.Fatalf("first response missing upstream headers: %d %v", first.Code, first.Header())
		}
		// 网关以自有请求 ID 替换上游 X-Request-ID，不能透出 upstream-request-id。
		if firstID := first.Header().Get("X-Request-ID"); firstID == "" || firstID == "upstream-request-id" {
			t.Fatalf("gateway request ID was not generated: %q", firstID)
		}
		// 相同请求再次发送，命中已完成记录并走重放路径。
		second := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, body, headers)
		// 重放必须保留状态码、正文、Content-Type 与白名单 Cache-Control，不重新请求上游。
		if second.Code != http.StatusOK || second.Body.String() != first.Body.String() ||
			second.Header().Get("Cache-Control") != "max-age=7" ||
			second.Header().Get("Content-Type") != "application/json" {
			t.Fatalf("replay did not preserve status/body/safe headers: %d %v %s", second.Code, second.Header(), second.Body.String())
		}
		// 重放响应需生成新的网关请求 ID，避免复用首次响应标识。
		if second.Header().Get("X-Request-ID") == "" || second.Header().Get("X-Request-ID") == first.Header().Get("X-Request-ID") {
			t.Fatal("replay must receive a fresh gateway request ID")
		}
		// 非白名单的秘密头绝不能通过重放泄漏。
		if second.Header().Get("X-Secret-Response") != "" {
			t.Fatal("non-allowlisted upstream response header leaked through replay")
		}
		// 幂等重放不得触发第二次上游调用。
		if calls.Load() != 1 {
			t.Fatalf("provider called %d times, want 1", calls.Load())
		}
	})

	t.Run("oversized completed response is not replayable and never re-calls upstream", func(t *testing.T) {
		var calls atomic.Int32
		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			calls.Add(1)
			w.Header().Set("Content-Type", "application/json")
			// 返回约 2 KiB 正文，超过随后设置的重放正文保存上限。
			_, _ = io.WriteString(w, fmt.Sprintf(`{"id":"big","object":"chat.completion","model":"test-model","choices":[{"index":0,"message":{"role":"assistant","content":%q},"finish_reason":"stop"}],"usage":{"prompt_tokens":10,"completion_tokens":4,"total_tokens":14}}`, strings.Repeat("x", 2048)))
		}))
		defer upstream.Close()
		env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
		// 将重放正文上限压低到 512 字节，确保首次响应正文必然超限。
		env.usage.MaxReplayBody = 512
		apiKey, _ := env.createKey(userAlice, "replay-too-big", 0)
		headers := map[string]string{"X-Run-ID": "run-big", "X-Call-ID": "call-big"}

		// 首次请求仍正常代理返回 200，仅跳过保存超限响应正文。
		first := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, body, headers)
		if first.Code != http.StatusOK {
			t.Fatalf("first response failed: %d %s", first.Code, first.Body.String())
		}
		rows := usageRows(t, env)
		// 超限仅影响重放快照：Usage 仍完成并记录 token，Replay 字段为空。
		if len(rows) != 1 || rows[0].Status != model.UsageStatusCompleted ||
			rows[0].Replay != nil ||
			rows[0].InputTokens != 10 || rows[0].OutputTokens != 4 {
			t.Fatalf("oversized response must complete usage without body storage: %+v", rows)
		}
		// 同 Call ID 再请求时因无可用快照，必须返回明确冲突。
		again := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, body, headers)
		// 不得退化为重新调用上游，错误体需说明 without replayable response。
		if again.Code != http.StatusConflict || !strings.Contains(again.Body.String(), "without replayable response") {
			t.Fatalf("oversized completed call must return explicit conflict, got %d %s", again.Code, again.Body.String())
		}
		// 再次请求后上游调用与 Usage 行数均不变，证明未重复计费。
		if calls.Load() != 1 || len(usageRows(t, env)) != 1 {
			t.Fatalf("oversized replay must not call upstream or add usage: calls=%d", calls.Load())
		}
	})

	t.Run("response body is never stored without a call id", func(t *testing.T) {
		upstream, _ := newCountingUpstream(t)
		env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
		apiKey, _ := env.createKey(userAlice, "no-call-body", 0)
		// 仅携带 X-Run-ID，不提供可建立幂等索引的 X-Call-ID。
		rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, body, map[string]string{"X-Run-ID": "run-no-call-body"})
		if rec.Code != http.StatusOK {
			t.Fatalf("chat failed: %d %s", rec.Code, rec.Body.String())
		}
		rows := usageRows(t, env)
		// 无 Call ID 时不得保存重放正文，避免不可索引的响应快照占用存储。
		if len(rows) != 1 || rows[0].Replay != nil {
			t.Fatalf("call without X-Call-ID must not store replay data: %+v", rows)
		}
	})
}

// TestCallIDLookupFailureReturns503 验证唯一键冲突且
// 现有状态不可读时属于存储故障，而不是允许转发。
func TestCallIDLookupFailureReturns503(t *testing.T) {
	upstream, calls := newCountingUpstream(t)
	env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
	apiKey, _ := env.createKey(userAlice, "lookup-failure", 0)
	body := `{"model":"test-model","temperature":0.2,"messages":[{"role":"user","content":"hi"}]}`
	headers := map[string]string{"X-Run-ID": "run-lookup-failure", "X-Call-ID": "call-lookup-failure"}

	// 先以正常请求建立一条已完成 Usage 记录，使后续同 Call ID 命中唯一键。
	first := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, body, headers)
	if first.Code != http.StatusOK {
		t.Fatalf("first request failed: %d %s", first.Code, first.Body.String())
	}
	// 注入 GORM 查询钩子让 usage_records 读取失败，模拟幂等状态查询时数据库不可用。
	if err := env.db.Callback().Query().Before("gorm:query").Register("test_fail_usage_lookup", func(tx *gorm.DB) {
		if tx.Statement != nil && tx.Statement.Table == "usage_records" {
			tx.AddError(errors.New("usage lookup unavailable"))
		}
	}); err != nil {
		t.Fatal(err)
	}
	// 再次发送同 Call ID 请求，此时查找既有记录会触发注入的数据库错误。
	second := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, body, headers)
	// 状态不可读属于存储故障，必须 fail-closed 返回 503，不能当作无记录继续转发。
	if second.Code != http.StatusServiceUnavailable || !strings.Contains(second.Body.String(), "usage state unavailable") {
		t.Fatalf("unreadable existing state must return 503, got %d %s", second.Code, second.Body.String())
	}
	// 不确定是否已处理时不得重试上游，provider 调用数仍为 1。
	if calls.Load() != 1 {
		t.Fatalf("provider called %d times after uncertain state, want 1", calls.Load())
	}
}

// TestRouteErrorProtocols 验证错误响应按协议区分：普通 JSON 接口使用统一信封，
// 只有 /v1/chat/completions 使用 OpenAI 错误体。
func TestRouteErrorProtocols(t *testing.T) {
	// 无需上游代理即可覆盖认证、路由与 405 错误协议路径。
	env := newTestEnv(t, 60, nil, zap.NewNop())
	// checkEnvelope 断言普通接口错误采用统一信封：code 等于 HTTP 状态、message 非空且 data 为 null。
	checkEnvelope := func(t *testing.T, rec *httptest.ResponseRecorder, status int) {
		t.Helper()
		if rec.Code != status {
			t.Fatalf("expected %d envelope error, got %d %s", status, rec.Code, rec.Body.String())
		}
		body := decodeEnvelope(t, rec)
		if body.Code != status || body.Message == "" || string(body.Data) != "null" {
			t.Fatalf("unexpected envelope error: %s", rec.Body.String())
		}
	}
	// checkOpenAI 断言聊天接口错误使用 OpenAI error 体，并完成字段解码校验。
	checkOpenAI := func(t *testing.T, rec *httptest.ResponseRecorder, status int) {
		t.Helper()
		if rec.Code != status {
			t.Fatalf("expected %d OpenAI error, got %d %s", status, rec.Code, rec.Body.String())
		}
		decodeError(t, rec)
	}

	// 聊天路由在缺失/无效 API Key 与错误 HTTP 方法时均使用 OpenAI 错误体。
	checkOpenAI(t, env.request("POST", "/v1/chat/completions", "", `{"model":"test-model","messages":[]}`, nil), http.StatusUnauthorized)
	checkOpenAI(t, env.request("POST", "/v1/chat/completions", "Bearer not-a-key", `{"model":"test-model","messages":[]}`, nil), http.StatusUnauthorized)
	checkOpenAI(t, env.request("GET", "/v1/chat/completions", "", "", nil), http.StatusMethodNotAllowed)

	// 其余管理与普通接口统一返回信封错误：鉴权失败、未知路由、错误方法及未定义的管理路径均遵循该协议。
	checkEnvelope(t, env.request("POST", "/v1/models/select", "", `{"model":"test-model"}`, nil), http.StatusUnauthorized)
	checkEnvelope(t, env.request("POST", "/v1/usage/query", "", `{"run_ids":["run-1"]}`, nil), http.StatusUnauthorized)
	checkEnvelope(t, env.request("GET", "/v1/usage/runs/run-1", "", "", nil), http.StatusUnauthorized)
	checkEnvelope(t, env.request("GET", "/v1/no-such-route", "", "", nil), http.StatusNotFound)
	checkEnvelope(t, env.request("GET", "/v1/models/spec", "", "", nil), http.StatusNotFound)
	checkEnvelope(t, env.request("GET", env.managementPath(), "", "", nil), http.StatusUnauthorized)
	checkEnvelope(t, env.request("GET", "/missing", "", "", nil), http.StatusNotFound)
	checkEnvelope(t, env.request("POST", "/health", "", "", nil), http.StatusMethodNotAllowed)
}

// TestBodyLimitsAndMalformedJSON 检查所有相关路由共用的解码器仍拒绝畸形 JSON 与超限请求体。
func TestBodyLimitsAndMalformedJSON(t *testing.T) {
	env := newTestEnv(t, 60, nil, zap.NewNop())
	apiKey, _ := env.createKey(userAlice, "body-limits", 0)
	auth := "Bearer " + apiKey
	// 同时准备 API Key 与 JWT 认证，覆盖聊天、模型选择、Usage 查询和 API Key 管理四类解码器。
	jwtAuth := env.jwtAuth(userAlice)

	// 表驱动覆盖畸形 JSON、尾随 JSON，以及模型选择/API Key 的 64 KiB 与 Usage 查询的 1 MiB 请求体上限。
	for _, tc := range []struct {
		name, path, body, authorization string
		status                          int
	}{
		// 聊天路由使用 Bearer API Key，畸形与尾随 JSON 均返回 400。
		{"chat malformed JSON", "/v1/chat/completions", `{bad`, auth, http.StatusBadRequest},
		{"chat trailing JSON", "/v1/chat/completions", `{"model":"test-model","messages":[]} {}`, auth, http.StatusBadRequest},
		// 模型选择路由限制 64 KiB 请求体，尾随内容同样视为非法。
		{"model select malformed JSON", "/v1/models/select", `{bad`, auth, http.StatusBadRequest},
		{"model select trailing JSON", "/v1/models/select", `{"model":"test-model"} []`, auth, http.StatusBadRequest},
		{"model select oversized body", "/v1/models/select", strings.Repeat(" ", 64<<10+1) + `{"model":"test-model"}`, auth, http.StatusRequestEntityTooLarge},
		// Usage 查询路由校验 JWT，限制 1 MiB 请求体。
		{"usage query malformed JSON", "/v1/usage/query", `{bad`, jwtAuth, http.StatusBadRequest},
		{"usage query trailing JSON", "/v1/usage/query", `{"run_ids":[]} {}`, jwtAuth, http.StatusBadRequest},
		{"usage query oversized body", "/v1/usage/query", strings.Repeat(" ", 1<<20+1) + `{"run_ids":["run-1"]}`, jwtAuth, http.StatusRequestEntityTooLarge},
		// API Key 管理路由校验 JWT，限制 64 KiB 请求体。
		{"api key malformed JSON", "/api-keys", `{bad`, jwtAuth, http.StatusBadRequest},
		{"api key trailing JSON", "/api-keys", `{} {}`, jwtAuth, http.StatusBadRequest},
		{"api key oversized body", "/api-keys", strings.Repeat(" ", 64<<10+1) + `{"name":"x","expires_in":0}`, jwtAuth, http.StatusRequestEntityTooLarge},
	} {
		t.Run(tc.name, func(t *testing.T) {
			// 每个用例只需断言状态码，并按所属路由协议断言错误体格式。
			rec := env.request("POST", tc.path, tc.authorization, tc.body, nil)
			// 状态码必须精确匹配 400/413，防止解码器回归为宽松解析。
			if rec.Code != tc.status {
				t.Fatalf("got %d %s, want %d", rec.Code, rec.Body.String(), tc.status)
			}
			// 聊天路由断言 OpenAI error 体，其余管理/普通路由断言统一信封。
			if tc.path == "/v1/chat/completions" {
				decodeError(t, rec)
			} else {
				decodeEnvelope(t, rec)
			}
		})
	}

	// 聊天请求 64 MiB 上限用流式空白字节触发，避免在测试源码中分配双份大字符串。
	t.Run("chat oversized body", func(t *testing.T) {
		// 用重复字节 Reader 提供 64 MiB+1 空白流，触发聊天路由的最大请求体限制。
		req := httptest.NewRequestWithContext(t.Context(), http.MethodPost, "/v1/chat/completions",
			&repeatingReader{remaining: 64<<20 + 1, value: ' '})
		// 设置认证与 JSON Content-Type，确保请求进入解码阶段。
		req.Header.Set("Authorization", auth)
		req.Header.Set("Content-Type", "application/json")
		rec := httptest.NewRecorder()
		env.engine.ServeHTTP(rec, req)
		if rec.Code != http.StatusRequestEntityTooLarge {
			t.Fatalf("got %d %s, want 413", rec.Code, rec.Body.String())
		}
		// 聊天路由的 413 同样遵循 OpenAI 错误体。
		decodeError(t, rec)
	})

	// 未压缩 JSON 契约之外的 Content-Encoding 在解码前统一返回 400，不尝试解释压缩字节。
	for _, tc := range []struct {
		name, path, authorization string
	}{
		{"chat", "/v1/chat/completions", auth},
		{"model select", "/v1/models/select", auth},
		{"usage query", "/v1/usage/query", jwtAuth},
		{"api key", "/api-keys", jwtAuth},
	} {
		t.Run("content encoding "+tc.name, func(t *testing.T) {
			// 携带 gzip Content-Encoding 的请求在四类路由上都应被统一拒绝。
			rec := env.request("POST", tc.path, tc.authorization, `{}`, map[string]string{"Content-Encoding": "gzip"})
			// 不支持的压缩编码返回 400 且错误消息为 invalid request body，不尝试解压。
			if rec.Code != http.StatusBadRequest || !strings.Contains(rec.Body.String(), "invalid request body") {
				t.Fatalf("got %d %s, want 400 invalid request body", rec.Code, rec.Body.String())
			}
		})
	}
}

// TestCallHeadersRejectUnstorableValues 验证 X-Run-ID / X-Call-ID 在入口校验存储列上限
// 与 UTF-8 合法性：非法值 400 且不触达上游，边界值 64 字符正常转发。
func TestCallHeadersRejectUnstorableValues(t *testing.T) {
	// 使用带调用计数的上游环境，验证非法头在入口即被拒绝而不触达供应商。
	upstream, calls := newCountingUpstream(t)
	env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
	apiKey, _ := env.createKey(userAlice, "call-header-bounds", 0)
	auth := "Bearer " + apiKey
	body := `{"model":"test-model","messages":[{"role":"user","content":"hi"}]}`

	// 表驱动覆盖超长（65 字符）与非法 UTF-8 两类不可存储值，分别作用于 Run/Call 头。
	for _, tc := range []struct {
		name   string
		header string
		value  string
	}{
		// 65 个 ASCII 字符超过存储列 64 字符上限。
		{"run too long", "X-Run-ID", strings.Repeat("r", 65)},
		{"call too long", "X-Call-ID", strings.Repeat("c", 65)},
		// 单个非法 UTF-8 字节不能被 MySQL 文本列安全保存。
		{"run invalid utf8", "X-Run-ID", string([]byte{0xff})},
		{"call invalid utf8", "X-Call-ID", string([]byte{0xfe})},
	} {
		t.Run(tc.name, func(t *testing.T) {
			// 每个非法值单独请求聊天接口，入口校验应返回 400。
			rec := env.request("POST", "/v1/chat/completions", auth, body, map[string]string{tc.header: tc.value})
			if rec.Code != http.StatusBadRequest {
				t.Fatalf("got %d %s, want 400", rec.Code, rec.Body.String())
			}
			// 聊天路由的错误体继续使用 OpenAI error 格式。
			decodeError(t, rec)
		})
	}
	// 所有非法头请求都必须在入口被拒绝，未触达上游。
	if calls.Load() != 0 {
		t.Fatalf("invalid call headers reached upstream: %d", calls.Load())
	}

	// 边界值：64 个多字节中文字符与 64 个 ASCII 字符均满足存储列 64 字符上限。
	boundary := strings.Repeat("界", 64)
	rec := env.request("POST", "/v1/chat/completions", auth, body, map[string]string{
		"X-Run-ID": boundary, "X-Call-ID": strings.Repeat("c", 64),
	})
	// 边界值应被接受返回 200，并原样回显多字节 X-Run-ID。
	if rec.Code != http.StatusOK || rec.Header().Get("X-Run-ID") != boundary {
		t.Fatalf("64-character call headers should be accepted: %d %v %s", rec.Code, rec.Header(), rec.Body.String())
	}
	// 边界请求成功转发一次上游。
	if calls.Load() != 1 {
		t.Fatalf("accepted request upstream calls = %d, want 1", calls.Load())
	}
}

// TestUpstreamEarlyHintsPreservesGatewayHeaders 验证上游 103 Early Hints 清空候选头表后，
// 最终 200 响应仍保留网关生成的请求 ID、CORS、调用关联与上下文事实头。
func TestUpstreamEarlyHintsPreservesGatewayHeaders(t *testing.T) {
	// 上游先发送 103 Early Hints（带 Link），随后清空该头并发送最终 200 JSON 响应，模拟 1xx 中间响应。
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Link", "</style.css>; rel=preload; as=style")
		w.WriteHeader(http.StatusEarlyHints)
		w.Header().Del("Link")
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, providerUsageResponse)
	}))
	defer upstream.Close()
	env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
	apiKey, _ := env.createKey(userAlice, "early-hints", 0)
	// 携带 X-Run-ID 与 Origin，验证 CORS 与调用关联头在 1xx 后不丢失。
	rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey,
		`{"model":"test-model","messages":[{"role":"user","content":"hi"}]}`,
		map[string]string{"X-Run-ID": "run-early", "Origin": "https://agent.example"})
	// 上游 1xx 不应打断最终 200 响应。
	if rec.Code != http.StatusOK {
		t.Fatalf("early hints request failed: %d %s", rec.Code, rec.Body.String())
	}
	header := rec.Header()
	// 最终响应须保留网关生成的 X-Request-ID、CORS、X-Run-ID 与上下文事实头。
	if header.Get("X-Request-ID") == "" || header.Get("Access-Control-Allow-Origin") != "*" ||
		header.Get("X-Run-ID") != "run-early" || header.Get("X-ModelGate-Context") == "" {
		t.Fatalf("1xx response wiped gateway headers: %v", header)
	}
	// 103 的临时 Link 头不得泄漏到最终响应，确保 1xx 头被正确清理。
	if header.Get("Link") != "" {
		t.Fatalf("provisional Link header leaked into final response: %v", header)
	}
}

// repeatingReader 以固定字节重复填充输出，供超大请求体边界测试使用而不预分配整段字符串。
type repeatingReader struct {
	remaining int
	value     byte
}

// Read 填满 p 直到剩余字节耗尽，然后返回 io.EOF。
func (r *repeatingReader) Read(p []byte) (int, error) {
	// 剩余字节耗尽后返回 io.EOF，符合 io.Reader 的结束语义。
	if r.remaining <= 0 {
		return 0, io.EOF
	}
	n := len(p)
	// 单次最多返回缓冲区长度，且不超过剩余字节数。
	if n > r.remaining {
		n = r.remaining
	}
	// 用固定字节填满本次可读切片。
	for i := range p[:n] {
		p[i] = r.value
	}
	// 扣减剩余计数并返回本次读取字节数，维持有限流式输出。
	r.remaining -= n
	return n, nil
}
