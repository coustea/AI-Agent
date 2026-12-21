// adapter_test.go 验证统一聊天请求按模型档案编译、不泄漏未知或私有字段，
// 并覆盖工具/图片能力门禁、非正输出上限拒绝以及孤立 tool_choice 的省略与转发。
package model_test

import (
	"encoding/json"
	"strings"
	"testing"

	"github.com/coustea/ModelGate/internal/config"
	"github.com/coustea/ModelGate/internal/llm"
)

// testTarget 构造支持工具与图片输入、输出上限 1024 的模型目标，
// 档案声明 max_tokens、[0,1] 采样范围及 high 推理的嵌套参数路径，供编译用例复用。
func testTarget() llm.Target {
	// 模型声明上下文与输出上限，其中 MaxOutputTokens 也是未指定请求上限时的默认值。
	spec := config.ModelSpec{
		ID: "public/model", Provider: "p", UpstreamModel: "upstream/model", Profile: "effort",
		Inputs: []string{"text", "image"}, SupportsTools: true, ContextWindow: 8192, MaxOutputTokens: 1024,
	}
	// 档案规定输出字段名、采样允许区间，以及 high 档位到点分嵌套路径的映射。
	profile := config.ModelProfile{
		OutputLimitField: "max_tokens",
		Temperature:      &config.SamplingRange{Min: 0, Max: 1}, TopP: &config.SamplingRange{Min: 0, Max: 1},
		Reasoning: map[string]map[string]any{"high": {"chat_template_kwargs.enable_thinking": true}},
	}
	// 返回的 Target 同时携带能力声明与编译档案，不依赖任何供应商名称分支。
	return llm.Target{Spec: spec, Profile: profile}
}

// TestCompileRequestWritesCanonicalSemantics 证明编译按档案写入上游字段并限制越界采样。
func TestCompileRequestWritesCanonicalSemantics(t *testing.T) {
	// 请求上限 2000 高于模型 1024，验证编译时按较小值截断而不是原样透传。
	limit := 2000
	// 温度 3 超出档案 [0,1]，验证越界采样值被钳制到上限 1。
	temperature := 3.0
	request := llm.ChatRequest{
		Messages:        []json.RawMessage{json.RawMessage(`{"role":"user","content":"hi"}`)},
		Tools:           []json.RawMessage{json.RawMessage(`{"type":"function","function":{"name":"f"}}`)},
		MaxOutputTokens: &limit, Temperature: &temperature, Reasoning: "high",
	}
	// 编译应产出可直接发往上游的标准 OpenAI 请求体。
	body, err := llm.CompileRequest(&request, testTarget())
	if err != nil {
		t.Fatal(err)
	}
	// 解码为通用 map，便于断言字段值并检查是否混入禁止的私有键。
	var payload map[string]any
	if err := json.Unmarshal(body, &payload); err != nil {
		t.Fatal(err)
	}
	// 上游模型名来自 Spec，输出上限取请求与模型声明的较小值，越界温度被钳制为 1。
	if payload["model"] != "upstream/model" || payload["max_tokens"] != float64(1024) || payload["temperature"] != float64(1) {
		t.Fatalf("unexpected compiled fields: %#v", payload)
	}
	// high 档位应展开为档案声明的嵌套路径，而不是写成原始推理字段。
	kwargs := payload["chat_template_kwargs"].(map[string]any)
	if kwargs["enable_thinking"] != true {
		t.Fatalf("reasoning mapping missing: %#v", payload)
	}
	// 历史遗留字段与目录私有字段不得透传；出现即表示旧协议字段或内部结构泄漏到上游。
	raw := string(body)
	for _, forbidden := range []string{"context_window", "llm_options", "reasoning_effort"} {
		if strings.Contains(raw, forbidden) {
			t.Fatalf("compiled body leaked %q: %s", forbidden, raw)
		}
	}
}

// TestCompileRequestOmitsUnsupportedControls 证明缺少或不支持的可选控制不会产生上游缺参错误。
func TestCompileRequestOmitsUnsupportedControls(t *testing.T) {
	// 不提供采样参数，且 reasoning=max 未在档案中声明，用于验证不支持的控制被安全省略。
	request := llm.ChatRequest{
		Messages: []json.RawMessage{json.RawMessage(`{"role":"user","content":"hi"}`)}, Reasoning: "max",
	}
	// 未声明档位应被忽略而不是猜测上游字段，因此编译不得报错。
	body, err := llm.CompileRequest(&request, testTarget())
	if err != nil {
		t.Fatal(err)
	}
	// 解析请求体以确认可选控制键完全不存在。
	var payload map[string]any
	if err := json.Unmarshal(body, &payload); err != nil {
		t.Fatal(err)
	}
	// 未请求或档案未映射的可选控制不得凭空写入，避免注入调用方未要求的控制或未知字段。
	for _, key := range []string{"temperature", "top_p", "reasoning_effort", "chat_template_kwargs"} {
		if _, exists := payload[key]; exists {
			t.Fatalf("optional control %q should be omitted: %#v", key, payload)
		}
	}
}

// TestCompileRequestRejectsMissingRequiredCapability 证明未声明的工具或图片能力在出站前拒绝。
func TestCompileRequestRejectsMissingRequiredCapability(t *testing.T) {
	// 构造不支持工具的模型目标，验证请求带上工具时会在编译阶段被拦截。
	target := testTarget()
	target.Spec.SupportsTools = false
	request := llm.ChatRequest{
		Messages: []json.RawMessage{json.RawMessage(`{"role":"user","content":"hi"}`)},
		Tools:    []json.RawMessage{json.RawMessage(`{"type":"function"}`)},
	}
	// 错误必须明确指出 tools 能力缺失，避免请求到达上游后才报参数错误。
	if _, err := llm.CompileRequest(&request, target); err == nil || !strings.Contains(err.Error(), "tools") {
		t.Fatalf("expected tools capability error, got %v", err)
	}

	// tool_choice 即使没有 tools 也声明了工具能力需求，缺少支持时同样拒绝。
	withoutTools := llm.ChatRequest{
		Messages:   []json.RawMessage{json.RawMessage(`{"role":"user","content":"hi"}`)},
		ToolChoice: json.RawMessage(`"auto"`),
	}
	// 仅携带 tool_choice 的请求同样需要工具能力，不能被当作普通请求放行。
	if _, err := llm.CompileRequest(&withoutTools, target); err == nil || !strings.Contains(err.Error(), "tools") {
		t.Fatalf("expected tool_choice capability error, got %v", err)
	}

	// 未声明的图片输入能力必须拒绝标准 "image" 块类型。
	target.Spec.SupportsTools = true
	target.Spec.Inputs = []string{"text"}
	// 恢复工具支持后移除 image 声明，构造含标准 image 内容块的消息验证独立校验分支。
	imageRequest := llm.ChatRequest{Messages: []json.RawMessage{json.RawMessage(
		`{"role":"user","content":[{"type":"image","source":{"type":"base64","data":"x"}}]}`,
	)}}
	// 缺少 image 输入能力时必须在出站前返回 image 相关错误。
	if _, err := llm.CompileRequest(&imageRequest, target); err == nil || !strings.Contains(err.Error(), "image") {
		t.Fatalf("expected image capability error, got %v", err)
	}
}

// TestCompileRequestValidatesOutputLimitAndToolChoice 证明非正输出上限被拒绝，
// 且单独提供的 tool_choice 在无 tools 时省略、有 tools 时原样写入上游。
func TestCompileRequestValidatesOutputLimitAndToolChoice(t *testing.T) {
	// 上限 0 属于非正数，编译应在发送上游前返回字段校验错误。
	zero := 0
	request := llm.ChatRequest{
		Messages:        []json.RawMessage{json.RawMessage(`{"role":"user","content":"hi"}`)},
		MaxOutputTokens: &zero,
	}
	// 错误消息需包含 max_output_tokens，便于调用方定位非法输出上限。
	if _, err := llm.CompileRequest(&request, testTarget()); err == nil || !strings.Contains(err.Error(), "max_output_tokens") {
		t.Fatalf("expected max_output_tokens error, got %v", err)
	}

	// 构造无 tools 但带 tool_choice 的请求，验证孤立控制字段被安全省略。
	choiceOnly := llm.ChatRequest{
		Messages:   []json.RawMessage{json.RawMessage(`{"role":"user","content":"hi"}`)},
		ToolChoice: json.RawMessage(`"none"`),
	}
	// 孤立 tool_choice 不应导致编译失败。
	body, err := llm.CompileRequest(&choiceOnly, testTarget())
	if err != nil {
		t.Fatal(err)
	}
	// 解码请求体检查 tool_choice 是否被正确省略。
	var payload map[string]any
	if err := json.Unmarshal(body, &payload); err != nil {
		t.Fatal(err)
	}
	// 无 tools 时 tool_choice 没有协议语义，不得写入上游请求体。
	if _, exists := payload["tool_choice"]; exists {
		t.Fatalf("tool_choice without tools should be omitted: %s", body)
	}

	// 复制请求并补上 tools，验证 tool_choice 在合法组合下原样传递。
	withTools := choiceOnly
	withTools.Tools = []json.RawMessage{json.RawMessage(`{"type":"function","function":{"name":"f"}}`)}
	// 带 tools 时编译应成功并保留工具及选择策略。
	body, err = llm.CompileRequest(&withTools, testTarget())
	if err != nil {
		t.Fatal(err)
	}
	// 重新解析编译后的请求体以断言 tool_choice 的最终取值。
	if err := json.Unmarshal(body, &payload); err != nil {
		t.Fatal(err)
	}
	// 有 tools 时 tool_choice 必须按原值 "none" 转发给上游。
	if payload["tool_choice"] != "none" {
		t.Fatalf("tool_choice was not forwarded with tools: %s", body)
	}
}
