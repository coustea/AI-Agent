// idempotency_test.go 验证 X-Call-ID 请求幂等重放、并发唯一约束、跨 API Key 隔离
// 以及 X-Run-ID / X-Call-ID 调用关联头在成功、错误与限流响应中的回显。
package router_test

import (
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/coustea/ModelGate/internal/model"
	"go.uber.org/zap"
)

// providerUsageResponse 是上游返回的标准非流式 JSON 响应，含 10/4/14 token 与 2 个缓存 token 供 Usage 断言。
const providerUsageResponse = `{
	"id":"chatcmpl-idem","object":"chat.completion","model":"test-model",
	"choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],
	"usage":{"prompt_tokens":10,"completion_tokens":4,"total_tokens":14,"prompt_tokens_details":{"cached_tokens":2}}
}`

// newCountingUpstream 启动固定返回 providerUsageResponse 的 httptest 上游并返回原子调用计数器，
// 用于断言幂等重放、冲突与跨 Key 隔离路径是否重复触达上游。
func newCountingUpstream(t *testing.T) (*httptest.Server, *atomic.Int32) {
	t.Helper()
	var calls atomic.Int32
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		// 每次进入 handler 即计数，保证任何触达上游的请求都会反映在断言中。
		calls.Add(1)
		w.Header().Set("Content-Type", "application/json")
		// 返回带 usage 明细的固定响应，供 Usage 落库与重放快照断言共用。
		_, _ = io.WriteString(w, providerUsageResponse)
	}))
	t.Cleanup(upstream.Close)
	return upstream, &calls
}

// compiledRequestFingerprint 返回统一请求编译后标准请求体的稳定指纹。
func compiledRequestFingerprint(t *testing.T) string {
	t.Helper()
	// 与网关编译后的标准请求体保持一致：max_tokens 来自模型输出上限，temperature 来自请求采样参数。
	return requestFingerprint(t, `{"model":"test-model","stream":false,"max_tokens":4096,"temperature":0.2,"thinking":{"type":"disabled"},"messages":[{"content":"hi","role":"user"}]}`)
}

// TestCallIDIdempotency 覆盖带 X-Call-ID 请求的完整幂等状态机：
// 完成响应重放、请求指纹冲突、处理中冲突、流式与缺失响应不可重放、未知状态拒绝、
// 并发仅一次转发、跨 API Key 隔离以及无 Call ID 不去重。
func TestCallIDIdempotency(t *testing.T) {
	// 基准非流式请求；temperature 0.2 与编译后指纹中的采样参数一致。
	const body = `{"model":"test-model","temperature":0.2,"reasoning":"off","messages":[{"role":"user","content":"hi"}]}`

	t.Run("completed non-stream replays saved response", func(t *testing.T) {
		upstream, calls := newCountingUpstream(t)
		env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
		apiKey, keyID := env.createKey(userAlice, "replay", 0)
		// 同一 API Key 与 Call ID 构成幂等重放身份；Run ID 仅用于关联调用与 Usage 记录。
		headers := map[string]string{"X-Run-ID": "run-replay", "X-Call-ID": "call-replay"}

		// 首次请求正常转发并生成持久化的已完成 Usage 记录。
		first := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, body, headers)
		if first.Code != http.StatusOK {
			t.Fatalf("first request failed: %d %s", first.Code, first.Body.String())
		}
		// 网关需原样回显调用关联头，便于调用方串联 Run 与 Call。
		if first.Header().Get("X-Call-ID") != "call-replay" || first.Header().Get("X-Run-ID") != "run-replay" {
			t.Fatalf("call headers not echoed: %v", first.Header())
		}
		// 幂等状态以 Usage 记录持久化，首次调用只应产生一行。
		rows := usageRows(t, env)
		if len(rows) != 1 {
			t.Fatalf("expected 1 usage record, got %d", len(rows))
		}
		row := rows[0]
		// 非流式完成记录需绑定 Call/Run/Key/编译后请求指纹，且 Streaming=false 并保存响应快照。
		if row.Status != model.UsageStatusCompleted || row.CallID == nil || *row.CallID != "call-replay" ||
			row.RunID != "run-replay" || row.APIKeyID != keyID || row.Model != "test-model" ||
			row.RequestHash != compiledRequestFingerprint(t) || row.Streaming || row.Replay == nil ||
			row.Replay.Status != http.StatusOK || row.Replay.ContentType != "application/json" ||
			row.Replay.Body != first.Body.String() {
			t.Fatalf("unexpected idempotent record: %+v", row)
		}
		// 上游 usage 明细必须完整落库，包括 cached_tokens 与总计 token。
		if row.CachedTokens != 2 || row.InputTokens != 10 || row.OutputTokens != 4 || row.TotalTokens != 14 {
			t.Fatalf("unexpected record usage: %+v", row)
		}

		// 相同 JSON 内容但键顺序不同，应视为同一请求指纹并直接重放已保存响应。
		reordered := `{"messages":[{"content":"hi","role":"user"}],"temperature":0.2,"model":"test-model","reasoning":"off"}`
		second := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, reordered, headers)
		if second.Code != http.StatusOK || second.Body.String() != first.Body.String() {
			t.Fatalf("replay mismatch: %d %q vs %q", second.Code, second.Body.String(), first.Body.String())
		}
		// 重放响应保留 Content-Type 并回显 X-Call-ID，不依赖上游重新生成。
		if second.Header().Get("Content-Type") != "application/json" || second.Header().Get("X-Call-ID") != "call-replay" {
			t.Fatalf("replay headers mismatch: %v", second.Header())
		}
		// 指纹命中后不得再次请求上游 provider。
		if calls.Load() != 1 {
			t.Fatalf("provider called %d times, want 1", calls.Load())
		}
		// 重放属于只读路径，不得追加第二条 Usage 记录。
		if len(usageRows(t, env)) != 1 {
			t.Fatalf("replay must not add usage records")
		}
	})

	t.Run("same call id with different request conflicts", func(t *testing.T) {
		upstream, calls := newCountingUpstream(t)
		env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
		apiKey, _ := env.createKey(userAlice, "different", 0)
		headers := map[string]string{"X-Run-ID": "run-different", "X-Call-ID": "call-different"}

		// 先以基准请求建立 Call ID 对应的已完成记录。
		if rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, body, headers); rec.Code != http.StatusOK {
			t.Fatalf("first request failed: %d %s", rec.Code, rec.Body.String())
		}
		// 仅改变 temperature，编译后请求指纹变化，与已有 Call ID 不匹配。
		changed := `{"model":"test-model","temperature":0.8,"reasoning":"off","messages":[{"role":"user","content":"hi"}]}`
		rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, changed, headers)
		// 同 Call ID 不同请求必须返回 409 与 OpenAI 风格错误体，拒绝覆盖原结果。
		if rec.Code != http.StatusConflict || !strings.Contains(rec.Body.String(), "different request") ||
			!strings.Contains(rec.Body.String(), `"error"`) {
			t.Fatalf("expected 409 conflict, got %d %s", rec.Code, rec.Body.String())
		}
		// 即使返回冲突，网关仍回显调用关联头便于定位。
		if rec.Header().Get("X-Call-ID") != "call-different" || rec.Header().Get("X-Run-ID") != "run-different" {
			t.Fatalf("conflict response must echo headers: %v", rec.Header())
		}
		// 冲突在进入上游前终止，既不调用 provider 也不新增 Usage。
		if calls.Load() != 1 || len(usageRows(t, env)) != 1 {
			t.Fatalf("conflict must not call provider or add usage: calls=%d rows=%d", calls.Load(), len(usageRows(t, env)))
		}
	})

	t.Run("in-progress call id conflicts without waiting", func(t *testing.T) {
		var calls atomic.Int32
		// started/release 两个通道卡住首个上游请求，稳定制造可观测的处理中窗口。
		started := make(chan struct{})
		release := make(chan struct{})
		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			// 仅首次上游调用阻塞并关闭 started，避免释放后重放再次阻塞。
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

		// 首个请求在后台执行，主协程等待其抵达上游后再发起冲突请求。
		firstCh := make(chan *httptest.ResponseRecorder, 1)
		go func() {
			firstCh <- env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, body, headers)
		}()
		// 超时兜底，防止上游未到达导致测试挂死。
		select {
		case <-started:
		case <-time.After(3 * time.Second):
			t.Fatal("first request never reached provider")
		}

		// 处理中遇到相同 Call ID 必须立即返回 409，不等待首个请求完成。
		rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, body, headers)
		if rec.Code != http.StatusConflict || !strings.Contains(rec.Body.String(), "in progress") {
			t.Fatalf("expected in-progress conflict, got %d %s", rec.Code, rec.Body.String())
		}
		// 处理中即使请求体不同也返回 409，但错误语义需区分请求指纹不一致。
		changed := `{"model":"test-model","temperature":0.8,"reasoning":"off","messages":[{"role":"user","content":"hi"}]}`
		rec = env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, changed, headers)
		if rec.Code != http.StatusConflict || !strings.Contains(rec.Body.String(), "different request") {
			t.Fatalf("expected different-request conflict, got %d %s", rec.Code, rec.Body.String())
		}
		// 冲突请求不得触达上游，当前仍只有首个调用计数。
		if calls.Load() != 1 {
			t.Fatalf("provider called %d times while in progress, want 1", calls.Load())
		}

		// 释放上游后首个请求完成，再以相同请求验证可重放已保存响应。
		close(release)
		first := <-firstCh
		if first.Code != http.StatusOK {
			t.Fatalf("first request failed after release: %d %s", first.Code, first.Body.String())
		}
		replay := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, body, headers)
		if replay.Code != http.StatusOK || replay.Body.String() != first.Body.String() {
			t.Fatalf("expected replay after completion: %d %q", replay.Code, replay.Body.String())
		}
		// 重放后上游调用与 Usage 记录仍各为 1，保证幂等副作用唯一。
		if calls.Load() != 1 || len(usageRows(t, env)) != 1 {
			t.Fatalf("completed call must not repeat provider or usage")
		}
	})

	t.Run("completed streaming call id cannot be replayed", func(t *testing.T) {
		var calls atomic.Int32
		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			calls.Add(1)
			w.Header().Set("Content-Type", "text/event-stream")
			// 上游按 SSE 协议返回 chunk 流、末尾 usage chunk 与 [DONE] 结束标记。
			_, _ = io.WriteString(w, "data: {\"id\":\"s1\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"test-model\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"hi\"},\"finish_reason\":\"stop\"}]}\n\n")
			_, _ = io.WriteString(w, "data: {\"id\":\"s1\",\"object\":\"chat.completion.chunk\",\"created\":1,\"model\":\"test-model\",\"choices\":[],\"usage\":{\"prompt_tokens\":10,\"completion_tokens\":4,\"total_tokens\":14}}\n\n")
			_, _ = io.WriteString(w, "data: [DONE]\n\n")
		}))
		defer upstream.Close()
		env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
		apiKey, _ := env.createKey(userAlice, "stream-replay", 0)
		headers := map[string]string{"X-Run-ID": "run-stream-replay", "X-Call-ID": "call-stream-replay"}
		// 流式请求同样携带 Call ID，首个请求应正常转发并消费完整 SSE 流。
		streamBody := `{"model":"test-model","stream":true,"reasoning":"off","messages":[{"role":"user","content":"hi"}]}`

		first := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, streamBody, headers)
		if first.Code != http.StatusOK {
			t.Fatalf("stream request failed: %d %s", first.Code, first.Body.String())
		}
		// 已完成的流式 Call ID 不支持重放，必须返回 409 并明确 streaming request。
		rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, streamBody, headers)
		if rec.Code != http.StatusConflict || !strings.Contains(rec.Body.String(), "streaming request") {
			t.Fatalf("expected streaming replay conflict, got %d %s", rec.Code, rec.Body.String())
		}
		// 拒绝重放时不得重调上游，也不得新增 Usage。
		if calls.Load() != 1 || len(usageRows(t, env)) != 1 {
			t.Fatalf("stream replay must not call provider or add usage")
		}
	})

	t.Run("completed without saved response conflicts", func(t *testing.T) {
		upstream, calls := newCountingUpstream(t)
		env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
		apiKey, keyID := env.createKey(userAlice, "no-saved", 0)
		hash := compiledRequestFingerprint(t)
		callID := "call-no-saved"
		// 直接构造已完成但未保存响应快照的历史记录，模拟超限响应或旧数据。
		insertUsageRecord(t, env, model.UsageRecord{
			RunID: "run-no-saved", CallID: &callID, UserID: userAlice, APIKeyID: keyID,
			Status: model.UsageStatusCompleted, UsageSource: model.UsageSourceProvider,
			RequestHash: hash, InputTokens: 1, OutputTokens: 1, TotalTokens: 2,
		})
		// 同指纹请求命中完成记录后因缺少可重放正文而拒绝。
		rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, body,
			map[string]string{"X-Run-ID": "run-no-saved", "X-Call-ID": callID})
		if rec.Code != http.StatusConflict || !strings.Contains(rec.Body.String(), "without replayable response") {
			t.Fatalf("expected conflict for missing saved response, got %d %s", rec.Code, rec.Body.String())
		}
		// 已完成状态不再允许触发上游，避免重复计费。
		if calls.Load() != 0 {
			t.Fatal("provider must not be called for completed call id")
		}
	})

	t.Run("unknown call id conflicts", func(t *testing.T) {
		upstream, calls := newCountingUpstream(t)
		env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
		apiKey, keyID := env.createKey(userAlice, "unknown-call", 0)
		hash := compiledRequestFingerprint(t)
		callID := "call-unknown-row"
		// 构造状态未知且无令牌统计的 Usage 记录，模拟处理中断。
		insertUsageRecord(t, env, model.UsageRecord{
			RunID: "run-unknown-row", CallID: &callID, UserID: userAlice, APIKeyID: keyID,
			Status: model.UsageStatusUnknown, UsageSource: model.UsageSourceUnknown,
			RequestHash: hash,
		})
		// 同 Call ID 命中未知状态记录时，网关必须拒绝而不是重新转发。
		rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, body,
			map[string]string{"X-Run-ID": "run-unknown-row", "X-Call-ID": callID})
		if rec.Code != http.StatusConflict || !strings.Contains(rec.Body.String(), "ended without usage") {
			t.Fatalf("expected unknown call conflict, got %d %s", rec.Code, rec.Body.String())
		}
		// 未知状态不可安全重试，provider 调用数保持 0。
		if calls.Load() != 0 {
			t.Fatal("provider must not be called for unknown call id")
		}
	})

	t.Run("concurrent same call id calls provider once", func(t *testing.T) {
		var calls atomic.Int32
		// 首个上游调用阻塞在 release 上，其余并发请求争抢同一 Call ID 唯一约束。
		started := make(chan struct{})
		release := make(chan struct{})
		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			// 首个上游调用关闭 started 通知主协程，所有调用都等待 release 放行。
			if calls.Add(1) == 1 {
				close(started)
			}
			<-release
			w.Header().Set("Content-Type", "application/json")
			_, _ = io.WriteString(w, providerUsageResponse)
		}))
		defer upstream.Close()
		// 高限流额度避免 8 个并发请求被 429 干扰幂等断言。
		env := newProxyEnv(t, upstream.URL, 1000, zap.NewNop())
		apiKey, _ := env.createKey(userAlice, "concurrent-call", 0)
		headers := map[string]string{"X-Run-ID": "run-concurrent", "X-Call-ID": "call-concurrent"}

		// 8 个相同请求并发发出，期望恰好 1 个成功、7 个冲突。
		const requests = 8
		responses := make(chan *httptest.ResponseRecorder, requests)
		var wg sync.WaitGroup
		for range requests {
			wg.Add(1)
			go func() {
				defer wg.Done()
				// 带缓冲通道避免测试 goroutine 阻塞在响应写入上。
				responses <- env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, body, headers)
			}()
		}
		// 等待胜出请求确认抵达上游，再由主协程收集其余冲突结果。
		select {
		case <-started:
		case <-time.After(3 * time.Second):
			t.Fatal("winning request never reached provider")
		}
		conflicts := 0
		// 逐个读取其余 7 个响应，每个都必须在胜出请求处理中时返回 409。
		for range requests - 1 {
			select {
			case rec := <-responses:
				if rec.Code != http.StatusConflict {
					t.Fatalf("losing concurrent request should conflict: %d %s", rec.Code, rec.Body.String())
				}
				conflicts++
			// 处理中冲突不能等待胜出者，超时即视为同步等待缺陷。
			case <-time.After(3 * time.Second):
				t.Fatal("losing requests did not return conflict while winner in progress")
			}
		}
		// 冲突数须恰为 7，保证没有并发请求漏判。
		if conflicts != requests-1 {
			t.Fatalf("got %d conflicts, want %d", conflicts, requests-1)
		}
		// 放行上游并等待全部 goroutine 退出，再读取唯一成功响应。
		close(release)
		wg.Wait()
		winner := <-responses
		if winner.Code != http.StatusOK {
			t.Fatalf("winning request failed: %d %s", winner.Code, winner.Body.String())
		}
		// 并发下数据库唯一约束与幂等逻辑需保证 provider 调用和 Usage 只发生一次。
		if calls.Load() != 1 || len(usageRows(t, env)) != 1 {
			t.Fatalf("provider/usage duplicated: calls=%d rows=%d", calls.Load(), len(usageRows(t, env)))
		}
	})

	t.Run("same call id on different api keys is independent", func(t *testing.T) {
		upstream, calls := newCountingUpstream(t)
		env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
		// 同一用户下创建两个 API Key，验证幂等范围按 Key 隔离。
		firstKey, _ := env.createKey(userAlice, "key-1", 0)
		secondKey, _ := env.createKey(userAlice, "key-2", 0)
		// 两个 Key 使用完全相同的 Run ID 与 Call ID，唯一差异是认证凭据。
		headers := map[string]string{"X-Run-ID": "run-shared", "X-Call-ID": "call-shared"}

		if rec := env.request("POST", "/v1/chat/completions", "Bearer "+firstKey, body, headers); rec.Code != http.StatusOK {
			t.Fatalf("first key failed: %d %s", rec.Code, rec.Body.String())
		}
		// 第二个 Key 的同名 Call ID 不应命中第一个 Key 的记录，需独立转发。
		if rec := env.request("POST", "/v1/chat/completions", "Bearer "+secondKey, body, headers); rec.Code != http.StatusOK {
			t.Fatalf("second key failed: %d %s", rec.Code, rec.Body.String())
		}
		// 幂等键包含 API Key 维度，两个 Key 各自产生一次上游调用与 Usage。
		if calls.Load() != 2 || len(usageRows(t, env)) != 2 {
			t.Fatalf("cross-key calls must be independent: calls=%d rows=%d", calls.Load(), len(usageRows(t, env)))
		}
	})

	t.Run("requests without call id are not deduplicated", func(t *testing.T) {
		upstream, calls := newCountingUpstream(t)
		env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
		apiKey, _ := env.createKey(userAlice, "no-call", 0)
		// 仅携带 X-Run-ID，不提供幂等所需的 X-Call-ID。
		headers := map[string]string{"X-Run-ID": "run-no-call"}

		// 连续发送两次相同请求，均不应被幂等去重。
		for range 2 {
			if rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, body, headers); rec.Code != http.StatusOK {
				t.Fatalf("request failed: %d %s", rec.Code, rec.Body.String())
			}
		}
		// 无 Call ID 时每次请求独立转发并各写一条 Usage。
		if calls.Load() != 2 || len(usageRows(t, env)) != 2 {
			t.Fatalf("requests without call id must both run: calls=%d rows=%d", calls.Load(), len(usageRows(t, env)))
		}
	})
}

// TestCallHeadersPassThroughAndEcho 验证 X-Run-ID/X-Call-ID 允许空格与斜杠等合法字符，
// 并在成功响应与路由错误响应中原样回显。
func TestCallHeadersPassThroughAndEcho(t *testing.T) {
	upstream, calls := newCountingUpstream(t)
	env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
	apiKey, _ := env.createKey(userAlice, "header-pass", 0)
	body := `{"model":"test-model","reasoning":"off","messages":[{"role":"user","content":"hi"}]}`

	// 空格和斜杠属于存储列允许的普通字符，不得被过滤或改写。
	headers := map[string]string{"X-Run-ID": "run with space", "X-Call-ID": "a/b"}
	rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, body, headers)
	if rec.Code != http.StatusOK {
		t.Fatalf("unexpected response: %d %s", rec.Code, rec.Body.String())
	}
	// 成功响应须原样回显调用关联头。
	if rec.Header().Get("X-Run-ID") != headers["X-Run-ID"] || rec.Header().Get("X-Call-ID") != headers["X-Call-ID"] {
		t.Fatalf("call headers were not echoed: %v", rec.Header())
	}
	if calls.Load() != 1 {
		t.Fatalf("provider calls = %d, want 1", calls.Load())
	}

	// 错误响应也回显调用关联 ID。
	rec = env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, `{"model":"missing","reasoning":"off","messages":[{"role":"user","content":"hi"}]}`,
		map[string]string{"X-Run-ID": "run-error-echo", "X-Call-ID": "call-error-echo"})
	if rec.Code != http.StatusNotFound {
		t.Fatalf("expected 404, got %d %s", rec.Code, rec.Body.String())
	}
	// 错误路径同样回显 X-Run-ID/X-Call-ID，便于调用方关联失败请求。
	if rec.Header().Get("X-Run-ID") != "run-error-echo" || rec.Header().Get("X-Call-ID") != "call-error-echo" {
		t.Fatalf("error response did not echo call headers: %v", rec.Header())
	}
}

// TestCallHeadersEchoedOnRateLimit 验证限流额度为 1 时第二个请求触发 429，
// 且限流错误响应仍原样回显 X-Run-ID/X-Call-ID。
func TestCallHeadersEchoedOnRateLimit(t *testing.T) {
	upstream, _ := newCountingUpstream(t)
	// 将每分钟额度设为 1，使第二个请求必然进入限流分支。
	env := newProxyEnv(t, upstream.URL, 1, zap.NewNop())
	apiKey, _ := env.createKey(userAlice, "rate-echo", 0)
	body := `{"model":"test-model","reasoning":"off","messages":[{"role":"user","content":"hi"}]}`
	headers := map[string]string{"X-Run-ID": "run-rate", "X-Call-ID": "call-rate"}

	if rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, body, headers); rec.Code != http.StatusOK {
		t.Fatalf("first request failed: %d %s", rec.Code, rec.Body.String())
	}
	// 第二个请求超过额度 1，应返回 429。
	rec := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, body, headers)
	if rec.Code != http.StatusTooManyRequests {
		t.Fatalf("expected 429, got %d %s", rec.Code, rec.Body.String())
	}
	// 429 错误体由限流分支直接写出，仍须回显调用关联头。
	if rec.Header().Get("X-Run-ID") != "run-rate" || rec.Header().Get("X-Call-ID") != "call-rate" {
		t.Fatalf("rate limit error must echo call headers: %v", rec.Header())
	}
}
