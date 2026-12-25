// normalize_test.go 验证 Provider Usage 归一化不变量、估算 Usage 不冒充 Provider、
// 完整响应 Provider 优先/估算回退，以及输出估算的 refusal 计数与结构有界性。
package metering_test

import (
	"encoding/json"
	"strings"
	"testing"

	"github.com/coustea/ModelGate/internal/metering"
	"github.com/coustea/ModelGate/internal/model"
)

// TestNormalizeProviderUsageReasoningAndInvariants 表驱动验证 NormalizeProviderUsage：
// 标准与别名 details/顶层字段回退、cached/reasoning 截断、非法值与溢出拒绝，
// 以及归一化后的响应 usage 字段与 UsageResult 事实一致。
func TestNormalizeProviderUsageReasoningAndInvariants(t *testing.T) {
	// 每个用例覆盖一条归一化契约：ok=false 表示拒绝残缺/非法统计，ok=true 时校验全部归一化字段。
	cases := []struct {
		name      string
		raw       string
		ok        bool
		input     int64
		output    int64
		cached    int64
		reasoning int64
	}{
		// 标准 prompt/completion 字段与 details 明细；provider 自报 total=999 必须被 input+output 覆盖。
		{
			name: "standard reasoning and cached details",
			raw: `{"prompt_tokens":10,"completion_tokens":8,"total_tokens":999,
				"prompt_tokens_details":{"cached_tokens":4},
				"completion_tokens_details":{"reasoning_tokens":3}}`,
			ok: true, input: 10, output: 8, cached: 4, reasoning: 3,
		},
		// input/output 别名与各自 details 明细同样可识别。
		{
			name: "alternative details fallback",
			raw: `{"input_tokens":9,"output_tokens":5,
				"input_tokens_details":{"cached_tokens":2},
				"output_tokens_details":{"reasoning_tokens":2}}`,
			ok: true, input: 9, output: 5, cached: 2, reasoning: 2,
		},
		// 缺少 details 时从顶层 reasoning_tokens 取推理计数。
		{
			name: "top-level reasoning fallback",
			raw:  `{"prompt_tokens":6,"completion_tokens":3,"reasoning_tokens":1}`,
			ok:   true, input: 6, output: 3, reasoning: 1,
		},
		// 负数 reasoning 非法，忽略后不能污染结果。
		{
			name: "invalid reasoning ignored",
			raw:  `{"prompt_tokens":6,"completion_tokens":3,"completion_tokens_details":{"reasoning_tokens":-2}}`,
			ok:   true, input: 6, output: 3, reasoning: 0,
		},
		// reasoning 不能超过 completion，超限时截断到 output。
		{
			name: "reasoning clamped to completion",
			raw:  `{"prompt_tokens":6,"completion_tokens":3,"completion_tokens_details":{"reasoning_tokens":99}}`,
			ok:   true, input: 6, output: 3, reasoning: 3,
		},
		// cached 不能超过 prompt，超限时截断到 input。
		{
			name: "cached clamped to prompt",
			raw:  `{"prompt_tokens":4,"completion_tokens":3,"prompt_tokens_details":{"cached_tokens":99}}`,
			ok:   true, input: 4, output: 3, cached: 4,
		},
		// 缺输出计数即不算完整 provider Usage，不能补零接受。
		{
			name: "missing output is not provider usage",
			raw:  `{"prompt_tokens":10}`,
			ok:   false,
		},
		// 输入/输出计数无合法非负候选时拒绝整条 Usage；负 cached/reasoning 明细忽略并回退。
		{
			name: "negative input is not provider usage",
			raw:  `{"prompt_tokens":-1,"completion_tokens":2}`,
			ok:   false,
		},
		// json.Number.Int64 拒绝小数，避免浮点截断后冒充整数计数。
		{
			name: "fractional tokens are invalid",
			raw:  `{"prompt_tokens":1.5,"completion_tokens":2}`,
			ok:   false,
		},
		// int64 边界相加溢出必须拒绝，避免持久化与聚合溢出。
		{
			name: "total overflow is invalid",
			raw:  `{"prompt_tokens":9223372036854775807,"completion_tokens":1}`,
			ok:   false,
		},
	}
	// 每个用例独立运行，便于定位具体违反的归一化契约。
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			// 直接以原始 JSON 字节调用入口，覆盖解码与字段归一化。
			normalized, result, ok := metering.NormalizeProviderUsage(json.RawMessage(tc.raw))
			// 接受/拒绝分类必须一致；误接受会把残缺统计写入持久化。
			if ok != tc.ok {
				t.Fatalf("ok=%v, want %v", ok, tc.ok)
			}
			// 拒绝路径只需确认返回 false，不检查未定义的结果字段。
			if !ok {
				return
			}
			// 持久化事实必须同时满足：total 由 input+output 推导、cached/reasoning 截断、来源标为 provider。
			if result.InputTokens != tc.input || result.OutputTokens != tc.output ||
				result.TotalTokens != tc.input+tc.output || result.CachedTokens != tc.cached ||
				result.ReasoningTokens != tc.reasoning || result.UsageSource != model.UsageSourceProvider {
				t.Fatalf("unexpected result: %+v", result)
			}
			// 写回响应的 usage 对象须与 UsageResult 一致，客户端看到同一组归一化值。
			if normalized["usage_source"] != model.UsageSourceProvider ||
				normalized["total_tokens"] != tc.input+tc.output ||
				normalized["reasoning_tokens"] != tc.reasoning {
				t.Fatalf("unexpected normalized usage: %+v", normalized)
			}
			// 即使原始响应没有 details，也必须补全标准 details 结构便于下游稳定读取。
			details, _ := normalized["prompt_tokens_details"].(map[string]any)
			if details == nil || details["cached_tokens"] != tc.cached {
				t.Fatalf("cached details missing: %+v", normalized)
			}
			// reasoning 明细同样补全，缺失或非法输入时写 0 而非省略字段。
			completionDetails, _ := normalized["completion_tokens_details"].(map[string]any)
			if completionDetails == nil || completionDetails["reasoning_tokens"] != tc.reasoning {
				t.Fatalf("reasoning details missing: %+v", normalized)
			}
		})
	}
}

// TestEstimatedUsageNeverClaimsProviderFields 验证估算 Usage 的事实与响应 payload 都标注 estimated、
// 方法名固定为 heuristic、推理计数为 0，以及结果计数 10/5/15 与 payload prompt_tokens 保持一致。
func TestEstimatedUsageNeverClaimsProviderFields(t *testing.T) {
	// 估算事实固定推理计数为 0，避免把未观察到的明细伪造成真实统计。
	result := metering.EstimatedUsage(10, 5)
	// 响应 payload 由 ResolveCompletionUsage 的回退分支构建，供客户端区分 provider 统计与本地估算。
	estimated, err := metering.ResolveCompletionUsage(rawFields(t, `{"choices":[]}`), 10)
	if err != nil {
		t.Fatal(err)
	}
	fields := estimated.Payload
	// 任一字段错标为 provider 或 total 不等于 10+5 都意味着估算冒充真实用量。
	if fields["usage_source"] != model.UsageSourceEstimated || fields["reasoning_tokens"] != int64(0) ||
		fields["estimation_method"] != "heuristic" || fields["prompt_tokens"] != int64(10) ||
		result.UsageSource != model.UsageSourceEstimated || result.ReasoningTokens != 0 ||
		result.InputTokens != 10 || result.OutputTokens != 5 || result.TotalTokens != 15 {
		t.Fatalf("estimated usage mislabeled: %+v %+v", fields, result)
	}
}

// TestResolveCompletionUsagePrefersProviderThenEstimates 验证 ResolveCompletionUsage 的优先级：
// 合法 provider usage 优先于输入估算；缺失 usage 时以输入估算和输出估算回退并标为 heuristic。
func TestResolveCompletionUsagePrefersProviderThenEstimates(t *testing.T) {
	// 仅提供合法 usage（choices 为空），证明 Provider 分支不需要输出估算参与。
	providerFields := rawFields(t, `{"usage":{"prompt_tokens":10,"completion_tokens":5},"choices":[]}`)
	// 即使传入 inputTokens=99，真实 provider 统计仍优先，估算值不得覆盖。
	provider, err := metering.ResolveCompletionUsage(providerFields, 99)
	if err != nil {
		t.Fatal(err)
	}
	// 结果与 payload 都要标为 provider，且计数严格取自 usage 字段。
	if provider.Result.UsageSource != model.UsageSourceProvider ||
		provider.Result.InputTokens != 10 || provider.Result.OutputTokens != 5 ||
		provider.Payload["usage_source"] != model.UsageSourceProvider {
		t.Fatalf("provider usage must win: %+v", provider)
	}

	// 完全没有 usage 字段：回退到基于 choices 文本和给定 inputTokens 的估算。
	estimatedFields := rawFields(t, `{"choices":[{"message":{"role":"assistant","content":"hello"}}]}`)
	estimated, err := metering.ResolveCompletionUsage(estimatedFields, 10)
	if err != nil {
		t.Fatal(err)
	}
	// 回退结果标为 estimated 并写明 heuristic 方法，输出估算必须为正。
	if estimated.Result.UsageSource != model.UsageSourceEstimated ||
		estimated.Result.InputTokens != 10 || estimated.Result.OutputTokens <= 0 ||
		estimated.Payload["usage_source"] != model.UsageSourceEstimated ||
		estimated.Payload["estimation_method"] != "heuristic" {
		t.Fatalf("missing provider usage must be estimated: %+v", estimated)
	}
}

// TestResolveCompletionUsageCountsRefusalAndBoundsOutputStructures 验证非流式输出估算
// 将 refusal 计入输出，并对 choices/tool_calls 数量与工具元数据大小保持有界。
func TestResolveCompletionUsageCountsRefusalAndBoundsOutputStructures(t *testing.T) {
	// estimate 固定输入估算为 10，隔离输入影响以便比较各输出结构估算值。
	estimate := func(t *testing.T, fields map[string]json.RawMessage) (metering.CompletionUsage, error) {
		t.Helper()
		return metering.ResolveCompletionUsage(fields, 10)
	}
	// 空 content 作为基线，仍包含 assistant 消息固定开销。
	empty, err := estimate(t, rawFields(t, `{"choices":[{"message":{"role":"assistant","content":""}}]}`))
	if err != nil {
		t.Fatal(err)
	}
	// refusal 与 content 写相同文本，验证 refusal 按可见输出等额计费。
	refusal, err := estimate(t, rawFields(t, `{"choices":[{"message":{"role":"assistant","refusal":"same text"}}]}`))
	if err != nil {
		t.Fatal(err)
	}
	// 对照组：相同文本放在 content 字段。
	content, err := estimate(t, rawFields(t, `{"choices":[{"message":{"role":"assistant","content":"same text"}}]}`))
	if err != nil {
		t.Fatal(err)
	}
	// refusal 必须严格高于空输出且与 content 等额；失败说明 refusal 被漏计或计费口径不一致。
	if refusal.Result.OutputTokens <= empty.Result.OutputTokens || refusal.Result.OutputTokens != content.Result.OutputTokens {
		t.Fatalf("refusal must be counted like content: empty=%d refusal=%d content=%d",
			empty.Result.OutputTokens, refusal.Result.OutputTokens, content.Result.OutputTokens)
	}

	// 生成 129 个最小 choice 对象，超过 maxOutputChoices=128，避免内容体积干扰数量上限断言。
	choices := make([]any, 129)
	for i := range choices {
		choices[i] = map[string]any{"index": i, "message": map[string]any{"role": "assistant", "content": ""}}
	}
	// 整包序列化模拟上游原始响应体。
	choicesPayload, err := json.Marshal(map[string]any{"choices": choices})
	if err != nil {
		t.Fatal(err)
	}
	// 超限累加器返回估算不可用错误，Finish 据此将调用标为 unknown 而非截断计费。
	if _, err := estimate(t, rawFields(t, string(choicesPayload))); err == nil {
		t.Fatal("excessive choice count must make output estimation unavailable")
	}

	// 1025 个 tool_calls 超过 maxOutputToolCalls=1024，验证工具调用数量同样有界。
	calls := make([]any, 1025)
	for i := range calls {
		calls[i] = map[string]any{"index": i, "function": map[string]any{"name": "f"}}
	}
	// 单 choice 包裹超量 tool_calls 数组。
	callsPayload, err := json.Marshal(map[string]any{"choices": []any{
		map[string]any{"message": map[string]any{"role": "assistant", "tool_calls": calls}},
	}})
	if err != nil {
		t.Fatal(err)
	}
	// 超量工具调用必须让输出估算失败，防止内存与估算开销失控。
	if _, err := estimate(t, rawFields(t, string(callsPayload))); err == nil {
		t.Fatal("excessive tool call count must make output estimation unavailable")
	}

	// 单个 tool_call 的 id 用 8MiB 字符串耗尽共享输出预算（maxOutputBytes=8MiB）。
	oversizedMetadata, err := json.Marshal(map[string]any{"choices": []any{
		map[string]any{"message": map[string]any{"role": "assistant", "tool_calls": []any{
			map[string]any{"id": strings.Repeat("x", 8<<20), "function": map[string]any{"name": "f"}},
		}}},
	}})
	if err != nil {
		t.Fatal(err)
	}
	// 工具元数据也必须消耗同一累计预算，超限时报错而不是静默部分计费。
	if _, err := estimate(t, rawFields(t, string(oversizedMetadata))); err == nil {
		t.Fatal("tool call metadata must consume the output accumulation budget")
	}
}
