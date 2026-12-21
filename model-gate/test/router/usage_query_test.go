// usage_query_test.go 验证 RunUsage 聚合语义（pending/unknown/complete/来源）与批量历史查询接口。
package router_test

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/coustea/ModelGate/internal/model"
	"go.uber.org/zap"
)

// TestRunUsageAggregationAndBatchQuery 直接插入多种状态、来源与归属的 UsageRecord，验证 POST /v1/usage/query
// 按 JWT 用户隔离并聚合每个 Run 的调用计数、Token、reasoning 与 mixed 来源，
// 同时覆盖重复 run_id 去重、同用户跨 API Key 聚合、跨用户过滤及空结果契约。
func TestRunUsageAggregationAndBatchQuery(t *testing.T) {
	env := newTestEnv(t, 60, nil, zap.NewNop())
	// Alice 创建 owner/other 两把 Key，Bob 创建独立 Key，用于构造同用户跨 Key 与跨用户数据。
	_, ownerID := env.createKey(userAlice, "owner", 0)
	_, otherID := env.createKey(userAlice, "other", 0)
	_, bobID := env.createKey(userBob, "bob", 0)
	aliceJWT := env.jwtAuth(userAlice)
	bobJWT := env.jwtAuth(userBob)

	// run1：completed(provider) + unknown → 已结束调用 2 次，Token 只计入 completed。
	insertUsageRecord(t, env, model.UsageRecord{
		RunID: "run1", UserID: userAlice, APIKeyID: ownerID, Status: model.UsageStatusCompleted,
		UsageSource: model.UsageSourceProvider, InputTokens: 10, OutputTokens: 5, TotalTokens: 15,
		CachedTokens: 2, ReasoningTokens: 3,
	})
	// unknown 记录只增加调用与 unknown 计数，不贡献 Token 数值。
	insertUsageRecord(t, env, model.UsageRecord{
		RunID: "run1", UserID: userAlice, APIKeyID: ownerID, Status: model.UsageStatusUnknown,
		UsageSource: model.UsageSourceUnknown,
	})
	// run2：completed(estimated) → 完整且来源 estimated。
	insertUsageRecord(t, env, model.UsageRecord{
		RunID: "run2", UserID: userAlice, APIKeyID: ownerID, Status: model.UsageStatusCompleted,
		UsageSource: model.UsageSourceEstimated, InputTokens: 20, OutputTokens: 5, TotalTokens: 25,
	})
	// run4：仅 pending → 不完整且不计入 model_calls。
	insertUsageRecord(t, env, model.UsageRecord{
		RunID: "run4", UserID: userAlice, APIKeyID: ownerID, Status: model.UsageStatusPending,
		UsageSource: model.UsageSourceUnknown,
	})
	// run5：completed/provider + unknown + completed/estimated（混合来源）。
	insertUsageRecord(t, env, model.UsageRecord{
		RunID: "run5", UserID: userAlice, APIKeyID: ownerID, Status: model.UsageStatusCompleted,
		UsageSource: model.UsageSourceProvider, InputTokens: 600, OutputTokens: 200, TotalTokens: 800,
		CachedTokens: 10, ReasoningTokens: 7,
	})
	// unknown 调用使 run5 的 complete 为 false，并计入 unknown_calls。
	insertUsageRecord(t, env, model.UsageRecord{
		RunID: "run5", UserID: userAlice, APIKeyID: ownerID, Status: model.UsageStatusUnknown,
		UsageSource: model.UsageSourceUnknown,
	})
	// 第二条 completed 来自 estimated，使 run5 的 Token 累加且来源变为 mixed。
	insertUsageRecord(t, env, model.UsageRecord{
		RunID: "run5", UserID: userAlice, APIKeyID: ownerID, Status: model.UsageStatusCompleted,
		UsageSource: model.UsageSourceEstimated, InputTokens: 900, OutputTokens: 100, TotalTokens: 1000,
	})
	// run3 属于同一用户的另一把 Key，聚合按 user_id 统计该用户全部 Key。
	insertUsageRecord(t, env, model.UsageRecord{
		RunID: "run3", UserID: userAlice, APIKeyID: otherID, Status: model.UsageStatusCompleted,
		UsageSource: model.UsageSourceProvider, InputTokens: 999, OutputTokens: 1, TotalTokens: 1000,
	})
	// bob-run 属于另一个用户，绝不能出现在 Alice 的结果中。
	insertUsageRecord(t, env, model.UsageRecord{
		RunID: "bob-run", UserID: userBob, APIKeyID: bobID, Status: model.UsageStatusCompleted,
		UsageSource: model.UsageSourceProvider, InputTokens: 777, OutputTokens: 1, TotalTokens: 778,
	})

	// 批量请求同时提交重复 run1、跨 Key 的 run3 与越权 bob-run，验证去重和用户过滤。
	rec := env.request("POST", "/v1/usage/query", aliceJWT,
		`{"run_ids":["run1","run2","run3","run4","run5","bob-run","run1"]}`, nil)
	if rec.Code != http.StatusOK {
		t.Fatalf("batch query failed: %d %s", rec.Code, rec.Body.String())
	}
	// 仅声明响应中的 runs 映射，统一信封由 decodeEnvelopeData 校验。
	var response struct {
		Runs map[string]map[string]any `json:"runs"`
	}
	decodeEnvelopeData(t, rec.Body.Bytes(), &response)
	// 查询含 6 个唯一 Run，bob-run 因跨用户被过滤，剩 5 个。
	if len(response.Runs) != 5 {
		t.Fatalf("expected 5 runs, got %v", response.Runs)
	}
	// 跨用户 Run 不能以空对象或任何形式出现在 Alice 响应中。
	if _, exists := response.Runs["bob-run"]; exists {
		t.Fatalf("cross-user run leaked into batch response")
	}

	// expectUsage 断言单个 Run 对象的计数、Token、cached、complete 与来源字段，name 用于失败定位。
	expectUsage := func(name string, got map[string]any, modelCalls, pending, unknown int, input, output, total any, cached float64, complete bool, source string) {
		t.Helper()
		if got == nil || got["model_calls"] != float64(modelCalls) || got["pending_calls"] != float64(pending) ||
			got["unknown_calls"] != float64(unknown) || got["input_tokens"] != input ||
			got["output_tokens"] != output || got["total_tokens"] != total ||
			got["cached_tokens"] != cached || got["complete"] != complete || got["usage_source"] != source {
			t.Fatalf("%s unexpected run usage: %v", name, got)
		}
	}
	// run1：completed+unknown 共 2 次已结束调用，Token 仅来自 provider，unknown 使其 complete=false。
	expectUsage("run1", response.Runs["run1"], 2, 0, 1, float64(10), float64(5), float64(15), 2, false, "provider")
	// run2：单条 estimated 完整记录，complete=true 且来源 estimated。
	expectUsage("run2", response.Runs["run2"], 1, 0, 0, float64(20), float64(5), float64(25), 0, true, "estimated")
	// run4：仅有 pending，model_calls=0、pending_calls=1，Token 为 null 且不完整、来源 unknown。
	expectUsage("run4", response.Runs["run4"], 0, 1, 0, nil, nil, nil, 0, false, "unknown")
	// run5：provider+estimated+unknown 混合，3 次已结束调用合计 1800 Token，来源 mixed 且因 unknown 不完整。
	expectUsage("run5", response.Runs["run5"], 3, 0, 1, float64(1500), float64(300), float64(1800), 10, false, "mixed")
	// run3：通过另一把 Key 落库但仍属于 Alice，应返回其 provider Token。
	expectUsage("run3", response.Runs["run3"], 1, 0, 0, float64(999), float64(1), float64(1000), 0, true, "provider")
	// reasoning 只累加各 Run 已结束记录：run1=3、run5=7，run2 无该字段应为 0。
	if response.Runs["run1"]["reasoning_tokens"] != float64(3) || response.Runs["run5"]["reasoning_tokens"] != float64(7) ||
		response.Runs["run2"]["reasoning_tokens"] != float64(0) {
		t.Fatalf("reasoning tokens were not aggregated correctly: %v", response.Runs)
	}

	// 同一用户轮换 Key 后，JWT 查询仍聚合该用户全部 Key 的 Run 记录。
	otherRec := env.request("POST", "/v1/usage/query", aliceJWT, `{"run_ids":["run1","run3","bob-run"]}`, nil)
	if otherRec.Code != http.StatusOK {
		t.Fatalf("other key query failed: %d %s", otherRec.Code, otherRec.Body.String())
	}
	var otherResponse struct {
		Runs map[string]map[string]any `json:"runs"`
	}
	decodeEnvelopeData(t, otherRec.Body.Bytes(), &otherResponse)
	// 同样的 run1/run3 仍可见，Bob 的 run 继续被过滤。
	if len(otherResponse.Runs) != 2 || otherResponse.Runs["run1"] == nil || otherResponse.Runs["run3"] == nil ||
		otherResponse.Runs["bob-run"] != nil {
		t.Fatalf("same-user key query failed: %v", otherResponse.Runs)
	}
	expectUsage("run3", otherResponse.Runs["run3"], 1, 0, 0, float64(999), float64(1), float64(1000), 0, true, "provider")

	// 跨用户严格隔离：Bob 只能看到自己的 run。
	bobRec := env.request("POST", "/v1/usage/query", bobJWT, `{"run_ids":["run1","run3","bob-run"]}`, nil)
	if bobRec.Code != http.StatusOK {
		t.Fatalf("bob query failed: %d %s", bobRec.Code, bobRec.Body.String())
	}
	var bobResponse struct {
		Runs map[string]map[string]any `json:"runs"`
	}
	decodeEnvelopeData(t, bobRec.Body.Bytes(), &bobResponse)
	// 共享的 Alice Run 不能泄漏给 Bob，响应仅包含 bob-run。
	if len(bobResponse.Runs) != 1 || bobResponse.Runs["bob-run"] == nil {
		t.Fatalf("cross-user isolation failed: %v", bobResponse.Runs)
	}
	expectUsage("bob-run", bobResponse.Runs["bob-run"], 1, 0, 0, float64(777), float64(1), float64(778), 0, true, "provider")

	// 缺失 run 的批量查询返回空对象，不返回零值占位。
	empty := env.request("POST", "/v1/usage/query", aliceJWT, `{"run_ids":["missing-run"]}`, nil)
	if empty.Code != http.StatusOK || empty.Body.String() != `{"code":0,"message":"ok","data":{"runs":{}}}` {
		t.Fatalf("unexpected empty batch response: %d %s", empty.Code, empty.Body.String())
	}

	// GET /v1/usage/runs/:run 保留，缺失 run 返回零值结构。
	single := env.request("GET", "/v1/usage/runs/missing-run", aliceJWT, "", nil)
	if single.Code != http.StatusOK {
		t.Fatalf("single query failed: %d %s", single.Code, single.Body.String())
	}
	summary := decodeObject(t, single.Body.Bytes())
	// 单 Run 接口对不存在 Run 返回全零计数、null Token、complete=false、来源 unknown，与批量空对象语义不同。
	if summary["model_calls"] != float64(0) || summary["pending_calls"] != float64(0) ||
		summary["unknown_calls"] != float64(0) || summary["complete"] != false ||
		summary["usage_source"] != "unknown" || summary["cached_tokens"] != float64(0) || summary["reasoning_tokens"] != float64(0) ||
		summary["input_tokens"] != nil || summary["output_tokens"] != nil || summary["total_tokens"] != nil {
		t.Fatalf("unexpected missing run summary: %v", summary)
	}
}

// TestRunUsageProviderSampleAndDuplicateBoundaries 验证一次 provider 样本调用可被查询且查询不产生额外记录，
// 并覆盖同一 Run 两次独立计量调用、重复 X-Call-ID 重放与 X-Usage-Mode: off 调用对聚合和上游调用次数的影响。
func TestRunUsageProviderSampleAndDuplicateBoundaries(t *testing.T) {
	const body = `{"model":"test-model","messages":[{"role":"user","content":"hi"}]}`
	// 统计上游实际调用次数；重复提交应命中重放而不增加该计数，off 请求仍抵达上游但不计量。
	var calls atomic.Int32
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{
			"id":"sample","object":"chat.completion","model":"test-model",
			"choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],
			"usage":{"prompt_tokens":120,"completion_tokens":30,"total_tokens":150}
		}`)
	}))
	defer upstream.Close()
	env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
	apiKey, _ := env.createKey(userAlice, "sample", 0)
	aliceJWT := env.jwtAuth(userAlice)

	// 首次调用携带 X-Run-ID 与 X-Call-ID，建立 provider 样本与可重放记录。
	first := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, body,
		map[string]string{"X-Run-ID": "run-sample", "X-Call-ID": "call-sample-1"})
	if first.Code != http.StatusOK {
		t.Fatalf("sample call failed: %d %s", first.Code, first.Body.String())
	}
	// readSummary 通过 JWT 读取 run-sample 单 Run 汇总并校验查询成功，减少多阶段重复请求代码。
	readSummary := func() map[string]any {
		t.Helper()
		rec := env.request("GET", "/v1/usage/runs/run-sample", aliceJWT, "", nil)
		if rec.Code != http.StatusOK {
			t.Fatalf("run usage query failed: %d %s", rec.Code, rec.Body.String())
		}
		return decodeObject(t, rec.Body.Bytes())
	}
	sample := readSummary()
	// 首次调用应为 provider 来源的完整单次样本：输入 120、输出 30、合计 150。
	if sample["input_tokens"] != float64(120) || sample["output_tokens"] != float64(30) ||
		sample["total_tokens"] != float64(150) || sample["usage_source"] != "provider" ||
		sample["complete"] != true || sample["model_calls"] != float64(1) {
		t.Fatalf("unexpected provider sample usage: %v", sample)
	}
	// 查询只读不改，不应因此新增 Usage 行。
	if rows := usageRows(t, env); len(rows) != 1 {
		t.Fatalf("usage query must not create additional rows: %+v", rows)
	}

	// 同一 Run 中两次独立且可计量的调用分别统计。
	// 第二次使用不同 X-Call-ID 但相同 X-Run-ID，作为独立可计量调用并入同一 Run。
	second := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, body,
		map[string]string{"X-Run-ID": "run-sample", "X-Call-ID": "call-sample-2"})
	if second.Code != http.StatusOK {
		t.Fatalf("second call failed: %d %s", second.Code, second.Body.String())
	}
	// 同一可重放请求重复提交直接重放，不额外调用上游也不增加 Token。
	// 复用 call-sample-1 应命中已保存响应重放，响应体与首次一致。
	replay := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, body,
		map[string]string{"X-Run-ID": "run-sample", "X-Call-ID": "call-sample-1"})
	if replay.Code != http.StatusOK || replay.Body.String() != first.Body.String() {
		t.Fatalf("replay changed response: %d %s", replay.Code, replay.Body.String())
	}
	// 第三次真实上游调用携带 X-Usage-Mode: off，不写 Usage 记录、不污染该 Run 的汇总。
	off := env.request("POST", "/v1/chat/completions", "Bearer "+apiKey, body,
		map[string]string{"X-Run-ID": "run-sample", "X-Call-ID": "call-sample-off", "X-Usage-Mode": "off"})
	if off.Code != http.StatusOK {
		t.Fatalf("usage-off call failed: %d %s", off.Code, off.Body.String())
	}
	// 上游仅被 first/second/off 各调用一次；replay 必须命中重放，总数应为 3。
	if calls.Load() != 3 {
		t.Fatalf("upstream calls = %d, want 3 (replay must not call upstream)", calls.Load())
	}
	aggregated := readSummary()
	// 两次计量调用各 150 Token 合并为 300、model_calls=2；off 与 replay 不污染汇总，全部 provider 故 complete=true。
	if aggregated["input_tokens"] != float64(240) || aggregated["output_tokens"] != float64(60) ||
		aggregated["total_tokens"] != float64(300) || aggregated["model_calls"] != float64(2) ||
		aggregated["usage_source"] != "provider" || aggregated["complete"] != true {
		t.Fatalf("unexpected aggregated run usage: %v", aggregated)
	}
	// 数据库只应存在两条计量记录，重放与 off 均不留 Usage 行。
	if rows := usageRows(t, env); len(rows) != 2 {
		t.Fatalf("expected only two metered calls, got %d", len(rows))
	}
}

// TestUsageQueryRequestShapesAndAuth 验证 POST /v1/usage/query 的 JSON 形状校验、宽松字段语义与 JWT/API Key 鉴权边界，
// 覆盖重复列表不限原始条目数、去重后唯一 run_id 超限拒绝，以及缺失/空白/特殊字符 Run ID 的宽松处理。
func TestUsageQueryRequestShapesAndAuth(t *testing.T) {
	env := newTestEnv(t, 60, nil, zap.NewNop())
	auth := env.jwtAuth(userAlice)
	apiKey, _ := env.createKey(userAlice, "query-shapes", 0)

	// 请求形状错误：非法 JSON、run_ids 非数组、元素非字符串都应返回 400 与统一信封错误消息。
	for _, tc := range []struct {
		name, body, contains string
	}{
		{"malformed json", `{bad`, "invalid request body"},
		{"string run_ids", `{"run_ids":"run1"}`, "invalid request body"},
		{"non-string element", `{"run_ids":[123]}`, "invalid request body"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			rec := env.request("POST", "/v1/usage/query", auth, tc.body, nil)
			if rec.Code != http.StatusBadRequest {
				t.Fatalf("expected 400, got %d %s", rec.Code, rec.Body.String())
			}
			// 错误响应必须仍是统一信封：code=400 且 message 精确匹配形状校验错误。
			if body := decodeEnvelope(t, rec); body.Code != http.StatusBadRequest ||
				body.Message != tc.contains {
				t.Fatalf("expected envelope message %q, got %d %s", tc.contains, rec.Code, rec.Body.String())
			}
		})
	}

	// 普通字段值不做业务校验，缺少列表时按空结果查询。
	// 缺失、空数组、null、空白与特殊字符 run_id 都按无匹配结果处理并返回 200。
	for _, tc := range []struct{ name, body string }{
		{"missing run_ids", `{}`},
		{"empty run_ids", `{"run_ids":[]}`},
		{"null run_ids", `{"run_ids":null}`},
		{"blank element", `{"run_ids":[""]}`},
		{"space element", `{"run_ids":["bad id"]}`},
		{"slash element", `{"run_ids":["a/b"]}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			rec := env.request("POST", "/v1/usage/query", auth, tc.body, nil)
			if rec.Code != http.StatusOK {
				t.Fatalf("expected 200, got %d %s", rec.Code, rec.Body.String())
			}
		})
	}

	// 重复列表只按唯一 run_id 查询，不限制原始条目数。
	// 构造 101 个重复 run1，原始条目数超过唯一上限但去重后仅 1 个，验证限制基于唯一值而非原始条目数。
	duplicates := make([]string, 101)
	for index := range duplicates {
		duplicates[index] = "run1"
	}
	payload, err := json.Marshal(map[string]any{"run_ids": duplicates})
	if err != nil {
		t.Fatal(err)
	}
	if rec := env.request("POST", "/v1/usage/query", auth, string(payload), nil); rec.Code != http.StatusOK {
		t.Fatalf("expected 200 for duplicated run ids, got %d %s", rec.Code, rec.Body.String())
	}

	// 去重后的唯一 run_id 数量有上限，超限请求直接 400。
	// 构造 101 个互不相同的 run_id，超过唯一数量上限应直接返回 400 并提示 too many run_ids。
	distinct := make([]string, 101)
	for index := range distinct {
		distinct[index] = "run-" + string(rune('a'+index%26)) + "-" + string(rune('a'+index/26))
	}
	distinctPayload, err := json.Marshal(map[string]any{"run_ids": distinct})
	if err != nil {
		t.Fatal(err)
	}
	if rec := env.request("POST", "/v1/usage/query", auth, string(distinctPayload), nil); rec.Code != http.StatusBadRequest ||
		!strings.Contains(rec.Body.String(), "too many run_ids") {
		t.Fatalf("expected 400 for excessive distinct run ids, got %d %s", rec.Code, rec.Body.String())
	}

	// 无 Authorization 查询 Usage 必须返回 401。
	if rec := env.request("POST", "/v1/usage/query", "", `{"run_ids":["run1"]}`, nil); rec.Code != http.StatusUnauthorized {
		t.Fatalf("query without auth: %d %s", rec.Code, rec.Body.String())
	}
	// API Key 只用于推理与模型目录，不能当 JWT 调用 Usage 查询；错误仍走统一信封。
	if rec := env.request("POST", "/v1/usage/query", "Bearer "+apiKey, `{"run_ids":["run1"]}`, nil); rec.Code != http.StatusUnauthorized ||
		decodeEnvelope(t, rec).Code != http.StatusUnauthorized {
		t.Fatalf("API key must not query usage: %d %s", rec.Code, rec.Body.String())
	}
}
