// adapter_test.go 验证 opencode-go 与 nvidia 的请求编译：思考参数映射、输出上限截断、采样夹逼与视觉门禁。
package model_test

import (
	"encoding/json"
	"strings"
	"testing"

	"github.com/coustea/ModelGate/internal/config"
	"github.com/coustea/ModelGate/internal/provider"
)

// compilerSpec 返回指定厂商的测试模型规格，输出上限 1024 用于验证取小与截断。
func compilerSpec(providerName string, vision bool) config.ModelSpec {
	return config.ModelSpec{
		ID:              "public/model",
		Provider:        providerName,
		Vision:          vision,
		ContextWindow:   8192,
		MaxOutputTokens: 1024,
	}
}

// compileJSON 调用 provider.Compile 并把结果解析为 map 便于按字段断言。
func compileJSON(t *testing.T, spec config.ModelSpec, req *provider.ChatRequest) ([]byte, map[string]any) {
	t.Helper()
	encoded, err := provider.Compile(spec, req)
	if err != nil {
		t.Fatal(err)
	}
	var payload map[string]any
	if err := json.Unmarshal(encoded, &payload); err != nil {
		t.Fatal(err)
	}
	return encoded, payload
}

// TestOpenCodeGoCompileModes 验证 opencode-go 的四档 DeepSeek 思考映射、输出截断、采样夹逼与 tools 透传。
func TestOpenCodeGoCompileModes(t *testing.T) {
	spec := compilerSpec(provider.OpenCodeGo, true)
	limit := 2000
	temperature := 3.0
	topP := -0.5
	tool := json.RawMessage(`{"type":"function","function":{"name":"f"}}`)

	for _, tc := range []struct{ mode, wantType, wantEffort string }{
		{"off", "disabled", ""},
		{"low", "enabled", "low"},
		{"high", "enabled", "high"},
		{"max", "enabled", "max"},
	} {
		t.Run(tc.mode, func(t *testing.T) {
			encoded, payload := compileJSON(t, spec, &provider.ChatRequest{
				Messages:        []json.RawMessage{json.RawMessage(`{"role":"user","content":"hi"}`)},
				Tools:           []json.RawMessage{tool},
				MaxOutputTokens: &limit,
				Temperature:     &temperature,
				TopP:            &topP,
				Reasoning:       tc.mode,
			})
			if payload["model"] != "public/model" || payload["max_tokens"] != float64(1024) ||
				payload["temperature"] != float64(2) || payload["top_p"] != float64(0) {
				t.Fatalf("unexpected compiled fields: %#v", payload)
			}
			if tools, ok := payload["tools"].([]any); !ok || len(tools) != 1 {
				t.Fatalf("tools not forwarded: %s", encoded)
			}
			thinking := payload["thinking"].(map[string]any)
			if thinking["type"] != tc.wantType {
				t.Fatalf("thinking.type = %v, want %q", thinking["type"], tc.wantType)
			}
			if tc.wantEffort == "" {
				if _, exists := payload["reasoning_effort"]; exists {
					t.Fatalf("off mode must omit reasoning_effort: %s", encoded)
				}
			} else if payload["reasoning_effort"] != tc.wantEffort {
				t.Fatalf("reasoning_effort = %v, want %q", payload["reasoning_effort"], tc.wantEffort)
			}
		})
	}
}

// TestNVIDIACompileModes 验证 NVIDIA Super VL 的四档 reasoning_effort 映射且不写入 thinking 字段。
func TestNVIDIACompileModes(t *testing.T) {
	spec := compilerSpec(provider.NVIDIA, true)
	spec.ID = "nvidia/nemotron-3.5-super-vl-120b-a12b"
	for _, tc := range []struct{ mode, want string }{
		{"off", "none"},
		{"low", "low"},
		{"high", "high"},
		{"max", "high"},
	} {
		t.Run(tc.mode, func(t *testing.T) {
			encoded, payload := compileJSON(t, spec, &provider.ChatRequest{
				Messages:  []json.RawMessage{json.RawMessage(`{"role":"user","content":"hi"}`)},
				Reasoning: tc.mode,
			})
			if payload["model"] != spec.ID || payload["reasoning_effort"] != tc.want {
				t.Fatalf("model = %v, reasoning_effort = %v, want %q", payload["model"], payload["reasoning_effort"], spec.ID)
			}
			if _, hasThinking := payload["thinking"]; hasThinking {
				t.Fatalf("nvidia model must not emit thinking: %s", encoded)
			}
			if payload["max_tokens"] != float64(1024) {
				t.Fatalf("max_tokens = %v, want 1024", payload["max_tokens"])
			}
		})
	}
}

// TestNVIDIACompileModelProfiles 验证 NVIDIA 逐模型差异：MiniMax/Step 不写 reasoning_effort，
// MiniMax 拒绝显式 tool_choice，其余已登记模型保留工具调用字段，未登记模型拒绝编译。
func TestNVIDIACompileModelProfiles(t *testing.T) {
	tool := json.RawMessage(`{"type":"function","function":{"name":"f"}}`)
	newRequest := func(mode string) *provider.ChatRequest {
		return &provider.ChatRequest{
			Messages:  []json.RawMessage{json.RawMessage(`{"role":"user","content":"hi"}`)},
			Tools:     []json.RawMessage{tool},
			Reasoning: mode,
		}
	}

	// 未显式支持思考参数的模型必须在所有档位省略 reasoning_effort，只转发工具定义。
	for _, modelID := range []string{
		"minimaxai/minimax-m3.1-flash",
		"stepfun-ai/step-5-preview",
	} {
		for _, mode := range []string{"off", "low", "high", "max"} {
			spec := compilerSpec(provider.NVIDIA, true)
			spec.ID = modelID
			_, payload := compileJSON(t, spec, newRequest(mode))
			if _, exists := payload["reasoning_effort"]; exists {
				t.Fatalf("%s %s must omit reasoning_effort: %#v", modelID, mode, payload)
			}
			if tools, ok := payload["tools"].([]any); !ok || len(tools) != 1 {
				t.Fatalf("%s %s tools not forwarded: %#v", modelID, mode, payload)
			}
		}
	}

	// 接受 tool_choice 的已登记模型转发显式约束。
	for _, modelID := range []string{
		"nvidia/nemotron-3.5-super-vl-120b-a12b",
		"stepfun-ai/step-5-preview",
	} {
		spec := compilerSpec(provider.NVIDIA, true)
		spec.ID = modelID
		request := newRequest("high")
		request.ToolChoice = json.RawMessage(`"required"`)
		_, payload := compileJSON(t, spec, request)
		if payload["tool_choice"] != "required" {
			t.Fatalf("%s tool_choice = %v, want required", modelID, payload["tool_choice"])
		}
	}

	// MiniMax 的 NIM schema 不接受 tool_choice，显式请求必须在出站前返回错误而不是静默丢弃约束。
	spec := compilerSpec(provider.NVIDIA, true)
	spec.ID = "minimaxai/minimax-m3.1-flash"
	request := newRequest("high")
	request.ToolChoice = json.RawMessage(`"required"`)
	if _, err := provider.Compile(spec, request); err == nil || !strings.Contains(err.Error(), "tool_choice") {
		t.Fatalf("expected tool_choice rejection, got %v", err)
	}

	// 未登记模型没有经过验证的 NIM 字段契约，编译必须失败而不是猜测默认行为。
	unknown := compilerSpec(provider.NVIDIA, true)
	unknown.ID = "nvidia/unregistered-model"
	if _, err := provider.Compile(unknown, newRequest("high")); err == nil || !strings.Contains(err.Error(), "no NVIDIA request profile") {
		t.Fatalf("expected unregistered profile rejection, got %v", err)
	}
}

// TestCompileValidationAndVisionGate 验证缺失/非法思考模式、非正输出上限、孤立 tool_choice、显式输出上限与图片门禁。
func TestCompileValidationAndVisionGate(t *testing.T) {
	messages := []json.RawMessage{json.RawMessage(`{"role":"user","content":"hi"}`)}
	spec := compilerSpec(provider.OpenCodeGo, true)
	for _, tc := range []struct {
		name, reasoning, wantErr string
	}{
		{"missing", "", "reasoning is required"},
		{"whitespace", "  ", "reasoning is required"},
		{"unknown", "xhigh", "unsupported reasoning mode"},
		{"legacy medium", "medium", "unsupported reasoning mode"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if _, err := provider.Compile(spec, &provider.ChatRequest{Messages: messages, Reasoning: tc.reasoning}); err == nil || !strings.Contains(err.Error(), tc.wantErr) {
				t.Fatalf("expected error containing %q, got %v", tc.wantErr, err)
			}
		})
	}

	textOnly := compilerSpec(provider.NVIDIA, false)
	if _, err := provider.Compile(textOnly, &provider.ChatRequest{
		Messages:  []json.RawMessage{json.RawMessage(`{"role":"user","content":[{"type":"image","source":{"type":"base64","data":"x"}}]}`)},
		Reasoning: "off",
	}); err == nil || !strings.Contains(err.Error(), "image") {
		t.Fatalf("expected image capability error, got %v", err)
	}

	zero := 0
	if _, err := provider.Compile(spec, &provider.ChatRequest{Messages: messages, MaxOutputTokens: &zero, Reasoning: "off"}); err == nil || !strings.Contains(err.Error(), "max_output_tokens") {
		t.Fatalf("expected max_output_tokens error, got %v", err)
	}

	// 请求上限小于模型上限时取请求值；大于模型上限时按模型上限截断。
	small := 200
	_, payload := compileJSON(t, spec, &provider.ChatRequest{Messages: messages, MaxOutputTokens: &small, Reasoning: "off"})
	if payload["max_tokens"] != float64(200) {
		t.Fatalf("max_tokens = %v, want 200", payload["max_tokens"])
	}

	choiceOnly := provider.ChatRequest{Messages: messages, ToolChoice: json.RawMessage(`"none"`), Reasoning: "off"}
	body, err := provider.Compile(spec, &choiceOnly)
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(string(body), "tool_choice") {
		t.Fatalf("tool_choice without tools should be omitted: %s", body)
	}
	choiceOnly.Tools = []json.RawMessage{json.RawMessage(`{"type":"function","function":{"name":"f"}}`)}
	body, err = provider.Compile(spec, &choiceOnly)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(body), `"tool_choice":"none"`) {
		t.Fatalf("tool_choice was not forwarded with tools: %s", body)
	}
}
