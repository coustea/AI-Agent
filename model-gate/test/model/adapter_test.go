// adapter_test.go 验证统一请求适配器按模型声明的协议转换思考与输出参数。
package model_test

import (
	"encoding/json"
	"testing"

	"github.com/coustea/ModelGate/internal/config"
	"github.com/coustea/ModelGate/internal/model"
)

// decodeFields 把测试请求体解析为可断言的上游字段。
func decodeFields(t *testing.T, body string) map[string]json.RawMessage {
	t.Helper()
	var fields map[string]json.RawMessage
	if err := json.Unmarshal([]byte(body), &fields); err != nil {
		t.Fatal(err)
	}
	return fields
}

// thinkingSpec 构造启用思考的模型规格。
func thinkingSpec(profile string, budget bool) config.ModelSpec {
	return config.ModelSpec{
		Provider: "nvidia", RequestProfile: profile,
		ContextWindow: 8192, MaxOutputTokens: 4096, Tokenizer: "heuristic",
		Thinking: config.ThinkingConfig{
			Supported:        true,
			DefaultEffort:    "high",
			SupportedEfforts: []string{"none", "low", "medium", "high"},
			Budget:           budget,
		},
	}
}

// TestAdaptRequestProfiles 验证每种模型协议只写入自己需要的上游字段。
func TestAdaptRequestProfiles(t *testing.T) {
	cases := []struct {
		name    string
		profile string
		budget  bool
		body    string
		check   func(t *testing.T, fields map[string]json.RawMessage)
	}{
		{
			name: "openai passthrough", profile: "openai",
			body: `{"model":"alias","reasoning_effort":"high","stream":true}`,
			check: func(t *testing.T, fields map[string]json.RawMessage) {
				if string(fields["reasoning_effort"]) != `"high"` {
					t.Fatalf("reasoning_effort = %s", fields["reasoning_effort"])
				}
				var opts map[string]bool
				_ = json.Unmarshal(fields["stream_options"], &opts)
				if !opts["include_usage"] {
					t.Fatal("stream include_usage not enabled")
				}
			},
		},
		{
			name: "nemotron", profile: "nemotron",
			body: `{"model":"alias","reasoning_effort":"high"}`,
			check: func(t *testing.T, fields map[string]json.RawMessage) {
				var kwargs map[string]any
				_ = json.Unmarshal(fields["chat_template_kwargs"], &kwargs)
				if kwargs["enable_thinking"] != true || string(fields["reasoning_effort"]) != `"high"` {
					t.Fatalf("unexpected nemotron fields: %s %s", fields["chat_template_kwargs"], fields["reasoning_effort"])
				}
			},
		},
		{
			name: "minimax disabled", profile: "minimax",
			body: `{"model":"alias","reasoning_effort":"none"}`,
			check: func(t *testing.T, fields map[string]json.RawMessage) {
				var kwargs map[string]any
				_ = json.Unmarshal(fields["chat_template_kwargs"], &kwargs)
				if kwargs["thinking_mode"] != "disabled" {
					t.Fatalf("thinking_mode = %v", kwargs["thinking_mode"])
				}
				if _, ok := kwargs["reasoning_effort"]; ok {
					t.Fatalf("disabled thinking kept reasoning_effort: %v", kwargs)
				}
			},
		},
		{
			name: "modelscope qwen budget", profile: "modelscope_qwen", budget: true,
			body: `{"model":"alias","reasoning_effort":"medium","max_tokens":4096}`,
			check: func(t *testing.T, fields map[string]json.RawMessage) {
				if string(fields["enable_thinking"]) != "true" || string(fields["thinking_budget"]) != "1024" {
					t.Fatalf("unexpected qwen fields: %s %s", fields["enable_thinking"], fields["thinking_budget"])
				}
			},
		},
		{
			name: "llamacpp qwen", profile: "llamacpp_qwen",
			body: `{"model":"alias","reasoning_effort":"high"}`,
			check: func(t *testing.T, fields map[string]json.RawMessage) {
				var kwargs map[string]any
				_ = json.Unmarshal(fields["chat_template_kwargs"], &kwargs)
				if kwargs["enable_thinking"] != true || kwargs["reasoning_effort"] != "high" {
					t.Fatalf("unexpected llamacpp fields: %v", kwargs)
				}
				if _, ok := fields["reasoning_effort"]; ok {
					t.Fatal("llamacpp must not receive top-level reasoning_effort")
				}
			},
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			fields := decodeFields(t, tc.body)
			if err := model.AdaptRequest(fields, thinkingSpec(tc.profile, tc.budget), true); err != nil {
				t.Fatal(err)
			}
			tc.check(t, fields)
		})
	}
}

// TestAdaptRequestDefaultsAndErrors 验证默认思考、上限收敛和非法参数拒绝。
func TestAdaptRequestDefaultsAndErrors(t *testing.T) {
	fields := decodeFields(t, `{"model":"alias"}`)
	if err := model.AdaptRequest(fields, thinkingSpec("nemotron", false), false); err != nil {
		t.Fatal(err)
	}
	if string(fields["max_tokens"]) != "4096" || string(fields["reasoning_effort"]) != `"high"` {
		t.Fatalf("defaults not applied: %v", fields)
	}
	overLimit := decodeFields(t, `{"model":"alias","max_tokens":9000}`)
	if err := model.AdaptRequest(overLimit, thinkingSpec("nemotron", false), false); err == nil {
		t.Fatal("over-limit max_tokens accepted")
	}

	unsupportedEffort := decodeFields(t, `{"model":"alias","reasoning_effort":"xhigh"}`)
	if err := model.AdaptRequest(unsupportedEffort, thinkingSpec("openai", false), false); err == nil {
		t.Fatal("unsupported reasoning_effort accepted")
	}

	legacy := decodeFields(t, `{"model":"alias","modelgate_thinking":false}`)
	if err := model.AdaptRequest(legacy, thinkingSpec("openai", false), false); err == nil {
		t.Fatal("legacy modelgate_thinking accepted")
	}

	noThinking := config.ModelSpec{ContextWindow: 8192, MaxOutputTokens: 4096, Tokenizer: "heuristic"}
	noThinkingEffort := decodeFields(t, `{"model":"alias","reasoning_effort":"high"}`)
	if err := model.AdaptRequest(noThinkingEffort, noThinking, false); err == nil {
		t.Fatal("reasoning_effort accepted for a model without thinking support")
	}
}
