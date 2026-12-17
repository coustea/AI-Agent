// normalize_test.go verifies provider Usage normalization invariants: both
// standard fields required, total derived from input+output, cached/reasoning
// clamped, invalid numbers ignored and estimated usage never claimed provider.
package metering_test

import (
	"encoding/json"
	"testing"

	"github.com/coustea/ModelGate/internal/database"
	"github.com/coustea/ModelGate/internal/metering"
)

func TestNormalizeProviderUsageReasoningAndInvariants(t *testing.T) {
	cases := []struct {
		name      string
		raw       string
		ok        bool
		input     int64
		output    int64
		cached    int64
		reasoning int64
	}{
		{
			name: "standard reasoning and cached details",
			raw: `{"prompt_tokens":10,"completion_tokens":8,"total_tokens":999,
				"prompt_tokens_details":{"cached_tokens":4},
				"completion_tokens_details":{"reasoning_tokens":3}}`,
			ok: true, input: 10, output: 8, cached: 4, reasoning: 3,
		},
		{
			name: "alternative details fallback",
			raw: `{"input_tokens":9,"output_tokens":5,
				"input_tokens_details":{"cached_tokens":2},
				"output_tokens_details":{"reasoning_tokens":2}}`,
			ok: true, input: 9, output: 5, cached: 2, reasoning: 2,
		},
		{
			name: "top-level reasoning fallback",
			raw:  `{"prompt_tokens":6,"completion_tokens":3,"reasoning_tokens":1}`,
			ok:   true, input: 6, output: 3, reasoning: 1,
		},
		{
			name: "invalid reasoning ignored",
			raw:  `{"prompt_tokens":6,"completion_tokens":3,"completion_tokens_details":{"reasoning_tokens":-2}}`,
			ok:   true, input: 6, output: 3, reasoning: 0,
		},
		{
			name: "reasoning clamped to completion",
			raw:  `{"prompt_tokens":6,"completion_tokens":3,"completion_tokens_details":{"reasoning_tokens":99}}`,
			ok:   true, input: 6, output: 3, reasoning: 3,
		},
		{
			name: "cached clamped to prompt",
			raw:  `{"prompt_tokens":4,"completion_tokens":3,"prompt_tokens_details":{"cached_tokens":99}}`,
			ok:   true, input: 4, output: 3, cached: 4,
		},
		{
			name: "missing output is not provider usage",
			raw:  `{"prompt_tokens":10}`,
			ok:   false,
		},
		{
			name: "negative input is not provider usage",
			raw:  `{"prompt_tokens":-1,"completion_tokens":2}`,
			ok:   false,
		},
		{
			name: "fractional tokens are invalid",
			raw:  `{"prompt_tokens":1.5,"completion_tokens":2}`,
			ok:   false,
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			normalized, counts, ok := metering.NormalizeProviderUsage(json.RawMessage(tc.raw))
			if ok != tc.ok {
				t.Fatalf("ok=%v, want %v", ok, tc.ok)
			}
			if !ok {
				return
			}
			if counts.InputTokens != tc.input || counts.OutputTokens != tc.output ||
				counts.TotalTokens != tc.input+tc.output || counts.CachedTokens != tc.cached ||
				counts.ReasoningTokens != tc.reasoning {
				t.Fatalf("unexpected counts: %+v", counts)
			}
			if normalized["usage_source"] != database.UsageSourceProvider ||
				normalized["total_tokens"] != tc.input+tc.output ||
				normalized["reasoning_tokens"] != tc.reasoning {
				t.Fatalf("unexpected normalized usage: %+v", normalized)
			}
			details, _ := normalized["prompt_tokens_details"].(map[string]any)
			if details == nil || details["cached_tokens"] != tc.cached {
				t.Fatalf("cached details missing: %+v", normalized)
			}
			completionDetails, _ := normalized["completion_tokens_details"].(map[string]any)
			if completionDetails == nil || completionDetails["reasoning_tokens"] != tc.reasoning {
				t.Fatalf("reasoning details missing: %+v", normalized)
			}
			result := metering.ProviderUsageResult(counts)
			if result.UsageSource != database.UsageSourceProvider || result.ReasoningTokens != tc.reasoning ||
				result.TotalTokens != result.InputTokens+result.OutputTokens {
				t.Fatalf("provider result mismatch: %+v", result)
			}
		})
	}
}

func TestEstimatedUsageNeverClaimsProviderFields(t *testing.T) {
	fields, result := metering.EstimatedUsageFields(10, 5, "heuristic")
	if fields["usage_source"] != database.UsageSourceEstimated || fields["reasoning_tokens"] != int64(0) ||
		result.UsageSource != database.UsageSourceEstimated || result.ReasoningTokens != 0 ||
		result.InputTokens != 10 || result.OutputTokens != 5 || result.TotalTokens != 15 {
		t.Fatalf("estimated usage mislabeled: %+v %+v", fields, result)
	}
}
