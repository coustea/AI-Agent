// usage_query_test.go 验证 RunUsage 聚合语义（pending/unknown/complete/来源）与批量历史查询接口。
package router_test

import (
	"encoding/json"
	"fmt"
	"net/http"
	"strings"
	"testing"

	"github.com/coustea/ModelGate/internal/database"
	"go.uber.org/zap"
)

func TestRunUsageAggregationAndBatchQuery(t *testing.T) {
	env := newTestEnv(t, 60, nil, zap.NewNop())
	ownerKey, ownerID := env.createKey(userAlice, "owner", 0)
	otherKey, otherID := env.createKey(userAlice, "other", 0)

	// run1：completed(provider) + unknown → 已结束调用 2 次，Token 只计入 completed。
	insertUsageRecord(t, env, database.UsageRecord{
		RunID: "run1", UserID: userAlice, APIKeyID: ownerID, Status: database.UsageStatusCompleted,
		UsageSource: database.UsageSourceProvider, InputTokens: 10, OutputTokens: 5, TotalTokens: 15,
		CachedTokens: 2, ReasoningTokens: 3,
	})
	insertUsageRecord(t, env, database.UsageRecord{
		RunID: "run1", UserID: userAlice, APIKeyID: ownerID, Status: database.UsageStatusUnknown,
		UsageSource: database.UsageSourceUnknown,
	})
	// run2：completed(estimated) → 完整且来源 estimated。
	insertUsageRecord(t, env, database.UsageRecord{
		RunID: "run2", UserID: userAlice, APIKeyID: ownerID, Status: database.UsageStatusCompleted,
		UsageSource: database.UsageSourceEstimated, InputTokens: 20, OutputTokens: 5, TotalTokens: 25,
	})
	// run4：仅 pending → 不完整且不计入 model_calls。
	insertUsageRecord(t, env, database.UsageRecord{
		RunID: "run4", UserID: userAlice, APIKeyID: ownerID, Status: database.UsageStatusPending,
		UsageSource: database.UsageSourceUnknown,
	})
	// run5：Tutor completed/provider + Summary unknown + Vision completed/estimated。
	insertUsageRecord(t, env, database.UsageRecord{
		RunID: "run5", UserID: userAlice, APIKeyID: ownerID, Status: database.UsageStatusCompleted,
		UsageSource: database.UsageSourceProvider, InputTokens: 600, OutputTokens: 200, TotalTokens: 800,
		CachedTokens: 10, ReasoningTokens: 7,
	})
	insertUsageRecord(t, env, database.UsageRecord{
		RunID: "run5", UserID: userAlice, APIKeyID: ownerID, Status: database.UsageStatusUnknown,
		UsageSource: database.UsageSourceUnknown,
	})
	insertUsageRecord(t, env, database.UsageRecord{
		RunID: "run5", UserID: userAlice, APIKeyID: ownerID, Status: database.UsageStatusCompleted,
		UsageSource: database.UsageSourceEstimated, InputTokens: 900, OutputTokens: 100, TotalTokens: 1000,
	})
	// run3 属于另一个 API Key，不能出现在 owner 的批量结果中。
	insertUsageRecord(t, env, database.UsageRecord{
		RunID: "run3", UserID: userAlice, APIKeyID: otherID, Status: database.UsageStatusCompleted,
		UsageSource: database.UsageSourceProvider, InputTokens: 999, OutputTokens: 1, TotalTokens: 1000,
	})

	rec := env.request("POST", "/v1/usage/query", "Bearer "+ownerKey,
		`{"run_ids":["run1","run2","run3","run4","run5","run1"]}`, nil)
	if rec.Code != http.StatusOK {
		t.Fatalf("batch query failed: %d %s", rec.Code, rec.Body.String())
	}
	var response struct {
		Runs map[string]map[string]any `json:"runs"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &response); err != nil {
		t.Fatalf("decode batch response %q: %v", rec.Body.String(), err)
	}
	if len(response.Runs) != 4 {
		t.Fatalf("expected 4 runs, got %v", response.Runs)
	}
	if _, exists := response.Runs["run3"]; exists {
		t.Fatalf("cross-key run leaked into batch response")
	}

	expectUsage := func(name string, got map[string]any, modelCalls, pending, unknown int, input, output, total any, cached float64, complete bool, source string) {
		t.Helper()
		if got == nil || got["model_calls"] != float64(modelCalls) || got["pending_calls"] != float64(pending) ||
			got["unknown_calls"] != float64(unknown) || got["input_tokens"] != input ||
			got["output_tokens"] != output || got["total_tokens"] != total ||
			got["cached_tokens"] != cached || got["complete"] != complete || got["usage_source"] != source {
			t.Fatalf("%s unexpected run usage: %v", name, got)
		}
	}
	expectUsage("run1", response.Runs["run1"], 2, 0, 1, float64(10), float64(5), float64(15), 2, false, "provider")
	expectUsage("run2", response.Runs["run2"], 1, 0, 0, float64(20), float64(5), float64(25), 0, true, "estimated")
	expectUsage("run4", response.Runs["run4"], 0, 1, 0, nil, nil, nil, 0, false, "unknown")
	expectUsage("run5", response.Runs["run5"], 3, 0, 1, float64(1500), float64(300), float64(1800), 10, false, "mixed")
	if response.Runs["run1"]["reasoning_tokens"] != float64(3) || response.Runs["run5"]["reasoning_tokens"] != float64(7) ||
		response.Runs["run2"]["reasoning_tokens"] != float64(0) {
		t.Fatalf("reasoning tokens were not aggregated correctly: %v", response.Runs)
	}

	// 交叉隔离：另一个 Key 查询同一批 run 只能看到自己的 run3。
	otherRec := env.request("POST", "/v1/usage/query", "Bearer "+otherKey, `{"run_ids":["run1","run2","run3"]}`, nil)
	if otherRec.Code != http.StatusOK {
		t.Fatalf("other key query failed: %d %s", otherRec.Code, otherRec.Body.String())
	}
	var otherResponse struct {
		Runs map[string]map[string]any `json:"runs"`
	}
	if err := json.Unmarshal(otherRec.Body.Bytes(), &otherResponse); err != nil {
		t.Fatal(err)
	}
	if len(otherResponse.Runs) != 1 || otherResponse.Runs["run3"] == nil {
		t.Fatalf("cross-key isolation failed: %v", otherResponse.Runs)
	}
	expectUsage("run3", otherResponse.Runs["run3"], 1, 0, 0, float64(999), float64(1), float64(1000), 0, true, "provider")

	// 缺失 run 的批量查询返回空对象，不返回零值占位。
	empty := env.request("POST", "/v1/usage/query", "Bearer "+ownerKey, `{"run_ids":["missing-run"]}`, nil)
	if empty.Code != http.StatusOK || empty.Body.String() != `{"runs":{}}` {
		t.Fatalf("unexpected empty batch response: %d %s", empty.Code, empty.Body.String())
	}

	// GET /v1/usage/runs/:run 保留，缺失 run 返回零值结构。
	single := env.request("GET", "/v1/usage/runs/missing-run", "Bearer "+ownerKey, "", nil)
	if single.Code != http.StatusOK {
		t.Fatalf("single query failed: %d %s", single.Code, single.Body.String())
	}
	summary := decodeObject(t, single.Body.Bytes())
	if summary["model_calls"] != float64(0) || summary["pending_calls"] != float64(0) ||
		summary["unknown_calls"] != float64(0) || summary["complete"] != false ||
		summary["usage_source"] != "unknown" || summary["cached_tokens"] != float64(0) || summary["reasoning_tokens"] != float64(0) ||
		summary["input_tokens"] != nil || summary["output_tokens"] != nil || summary["total_tokens"] != nil {
		t.Fatalf("unexpected missing run summary: %v", summary)
	}
	if bad := env.request("GET", "/v1/usage/runs/bad%20id", "Bearer "+ownerKey, "", nil); bad.Code != http.StatusBadRequest {
		t.Fatalf("expected 400 for invalid run id, got %d %s", bad.Code, bad.Body.String())
	}
}

func TestUsageQueryValidation(t *testing.T) {
	env := newTestEnv(t, 60, nil, zap.NewNop())
	apiKey, _ := env.createKey(userAlice, "query-validation", 0)

	invalidBodies := []struct {
		name, body, contains string
	}{
		{"malformed json", `{bad`, "invalid request body"},
		{"missing run_ids", `{}`, "run_ids is required"},
		{"empty run_ids", `{"run_ids":[]}`, "run_ids is required"},
		{"null run_ids", `{"run_ids":null}`, "run_ids is required"},
		{"string run_ids", `{"run_ids":"run1"}`, "invalid request body"},
		{"non-string element", `{"run_ids":[123]}`, "invalid request body"},
		{"blank element", `{"run_ids":[""]}`, "invalid run ID"},
		{"space element", `{"run_ids":["bad id"]}`, "invalid run ID"},
		{"slash element", `{"run_ids":["a/b"]}`, "invalid run ID"},
		{"too long element", `{"run_ids":["` + strings.Repeat("a", 65) + `"]}`, "invalid run ID"},
	}
	for _, tc := range invalidBodies {
		t.Run(tc.name, func(t *testing.T) {
			rec := env.request("POST", "/v1/usage/query", "Bearer "+apiKey, tc.body, nil)
			if rec.Code != http.StatusBadRequest || !strings.Contains(rec.Body.String(), tc.contains) ||
				!strings.Contains(rec.Body.String(), `"error"`) {
				t.Fatalf("expected 400 OpenAI error containing %q, got %d %s", tc.contains, rec.Code, rec.Body.String())
			}
		})
	}

	// 去重前长度校验：101 个相同 id 也必须拒绝。
	duplicates := make([]string, 101)
	for index := range duplicates {
		duplicates[index] = "run1"
	}
	payload, err := json.Marshal(map[string]any{"run_ids": duplicates})
	if err != nil {
		t.Fatal(err)
	}
	rec := env.request("POST", "/v1/usage/query", "Bearer "+apiKey, string(payload), nil)
	if rec.Code != http.StatusBadRequest || !strings.Contains(rec.Body.String(), "at most 100") ||
		!strings.Contains(rec.Body.String(), `"error"`) {
		t.Fatalf("expected 400 for 101 raw entries, got %d %s", rec.Code, rec.Body.String())
	}

	// 恰好 100 个唯一 id 允许查询。
	unique := make([]string, 100)
	for index := range unique {
		unique[index] = fmt.Sprintf("run-%d", index)
	}
	payload, err = json.Marshal(map[string]any{"run_ids": unique})
	if err != nil {
		t.Fatal(err)
	}
	if rec := env.request("POST", "/v1/usage/query", "Bearer "+apiKey, string(payload), nil); rec.Code != http.StatusOK {
		t.Fatalf("expected 200 for 100 run ids, got %d %s", rec.Code, rec.Body.String())
	}

	if rec := env.request("POST", "/v1/usage/query", "", `{"run_ids":["run1"]}`, nil); rec.Code != http.StatusUnauthorized {
		t.Fatalf("query without api key: %d %s", rec.Code, rec.Body.String())
	}
}
