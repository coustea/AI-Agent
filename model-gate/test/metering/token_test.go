package metering_test

import (
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"testing"

	"github.com/coustea/ModelGate/internal/config"
	"github.com/coustea/ModelGate/internal/metering"
)

func testModels() map[string]config.ModelSpec {
	return map[string]config.ModelSpec{
		"vision-model": {
			Provider: "p", ContextWindow: 8192, MaxOutputTokens: 1024,
			Tokenizer: "heuristic", SupportsVision: true, SupportsTools: true,
		},
		"text-model": {
			Provider: "p", ContextWindow: 4096, MaxOutputTokens: 512,
			Tokenizer: "heuristic", SupportsVision: false, SupportsTools: false,
		},
		"unsupported-tokenizer": {
			Provider: "p", ContextWindow: 4096, MaxOutputTokens: 512,
			Tokenizer: "tiktoken:unknown", SupportsVision: false,
		},
	}
}

func newTestEstimator(t *testing.T) *metering.TokenEstimator {
	t.Helper()
	estimator, err := metering.NewTokenEstimator(0.05)
	if err != nil {
		t.Fatal(err)
	}
	return estimator
}

func rawMessages(t *testing.T, messages ...map[string]any) []json.RawMessage {
	t.Helper()
	out := make([]json.RawMessage, 0, len(messages))
	for _, message := range messages {
		data, err := json.Marshal(message)
		if err != nil {
			t.Fatal(err)
		}
		out = append(out, data)
	}
	return out
}

func tokenizeFields(t *testing.T, model string, messages []json.RawMessage, extra map[string]any) map[string]json.RawMessage {
	t.Helper()
	body := map[string]any{"model": model, "messages": messages}
	for key, value := range extra {
		body[key] = value
	}
	data, err := json.Marshal(body)
	if err != nil {
		t.Fatal(err)
	}
	var fields map[string]json.RawMessage
	if err := json.Unmarshal(data, &fields); err != nil {
		t.Fatal(err)
	}
	return fields
}

func rawFields(t *testing.T, body string) map[string]json.RawMessage {
	t.Helper()
	var fields map[string]json.RawMessage
	if err := json.Unmarshal([]byte(body), &fields); err != nil {
		t.Fatal(err)
	}
	return fields
}

func TestTokenizeDifferentModelsAndSpecs(t *testing.T) {
	estimator := newTestEstimator(t)
	messages := rawMessages(t,
		map[string]any{"role": "system", "content": "你是一个 AI 助手"},
		map[string]any{"role": "user", "content": "解释 Go GMP 调度模型"},
	)
	vision, err := estimator.Tokenize(testModels()["vision-model"], tokenizeFields(t, "vision-model", messages, nil))
	if err != nil {
		t.Fatal(err)
	}
	if vision.Model != "vision-model" || vision.ContextWindow != 8192 || vision.MaxOutputTokens != 1024 {
		t.Fatalf("unexpected model spec in result: %+v", vision)
	}
	if vision.Tokenizer != "heuristic" || !vision.Estimated || vision.EstimationMethod != "heuristic" {
		t.Fatalf("expected explicit heuristic estimation: %+v", vision)
	}
	if len(vision.MessageTokens) != 2 || vision.InputTokens <= 0 || vision.InputTokens != vision.MessageTokens[0]+vision.MessageTokens[1] {
		t.Fatalf("unexpected token breakdown: %+v", vision)
	}

	text, err := estimator.Tokenize(testModels()["text-model"], tokenizeFields(t, "text-model", messages, nil))
	if err != nil {
		t.Fatal(err)
	}
	if text.ContextWindow != 4096 || text.MaxOutputTokens != 512 {
		t.Fatalf("model spec was not switched: %+v", text)
	}
	if text.InputTokens != vision.InputTokens {
		t.Fatalf("same text under same tokenizer should match: %d vs %d", text.InputTokens, vision.InputTokens)
	}
}

func TestTokenizeMessageStructuresAndTools(t *testing.T) {
	estimator := newTestEstimator(t)
	vision := testModels()["vision-model"]
	stringContent := tokenizeFields(t, "vision-model", rawMessages(t,
		map[string]any{"role": "user", "content": "hello world"},
	), nil)
	arrayContent := tokenizeFields(t, "vision-model", rawMessages(t,
		map[string]any{"role": "user", "content": []any{
			map[string]any{"type": "text", "text": "hello "},
			map[string]any{"type": "text", "text": "world"},
		}},
	), nil)
	a, err := estimator.Tokenize(vision, stringContent)
	if err != nil {
		t.Fatal(err)
	}
	b, err := estimator.Tokenize(vision, arrayContent)
	if err != nil {
		t.Fatal(err)
	}
	if a.InputTokens != b.InputTokens {
		t.Fatalf("plain text and text blocks differ: %d vs %d", a.InputTokens, b.InputTokens)
	}

	toolCall := tokenizeFields(t, "vision-model", rawMessages(t,
		map[string]any{
			"role": "assistant", "content": "",
			"tool_calls": []any{map[string]any{
				"id": "c1", "type": "function",
				"function": map[string]any{"name": "lookup", "arguments": `{"topic":"gmp"}`},
			}},
		},
		map[string]any{"role": "tool", "tool_call_id": "c1", "name": "lookup", "content": "结果"},
	), nil)
	plain := tokenizeFields(t, "vision-model", rawMessages(t,
		map[string]any{"role": "assistant", "content": "结果"},
	), nil)
	withTool, err := estimator.Tokenize(vision, toolCall)
	if err != nil {
		t.Fatal(err)
	}
	withoutTool, err := estimator.Tokenize(vision, plain)
	if err != nil {
		t.Fatal(err)
	}
	if withTool.InputTokens <= withoutTool.InputTokens || len(withTool.MessageTokens) != 2 {
		t.Fatalf("tool call fields not counted: %+v vs %+v", withTool, withoutTool)
	}

	toolDef := map[string]any{
		"type": "function",
		"function": map[string]any{
			"name":        "lookup",
			"description": "查询指定主题的详细资料",
			"parameters": map[string]any{
				"type":       "object",
				"properties": map[string]any{"topic": map[string]any{"type": "string"}},
			},
		},
	}
	withTools, err := estimator.Tokenize(vision, tokenizeFields(t, "vision-model", rawMessages(t,
		map[string]any{"role": "user", "content": "hello world"},
	), map[string]any{"tools": []any{toolDef}}))
	if err != nil {
		t.Fatal(err)
	}
	if withTools.ToolTokens <= 0 || withTools.InputTokens != a.InputTokens+withTools.ToolTokens {
		t.Fatalf("tool definition tokens not added: %+v", withTools)
	}
}

func TestTokenizeSchemasExtensionsAndCapabilityChecks(t *testing.T) {
	estimator := newTestEstimator(t)
	vision := testModels()["vision-model"]
	text := testModels()["text-model"]
	messages := rawMessages(t, map[string]any{"role": "user", "content": "hi"})
	plain, err := estimator.Tokenize(vision, tokenizeFields(t, "vision-model", messages, nil))
	if err != nil {
		t.Fatal(err)
	}

	responseFormat := map[string]any{
		"type": "json_schema",
		"json_schema": map[string]any{
			"name": "answer",
			"schema": map[string]any{
				"type": "object",
				"properties": map[string]any{
					"long_field": map[string]any{"type": "string", "description": strings.Repeat("schema description ", 20)},
				},
				"required": []string{"long_field"},
			},
		},
	}
	withFormat, err := estimator.Tokenize(vision, tokenizeFields(t, "vision-model", messages, map[string]any{
		"response_format": responseFormat,
		"tool_choice":     "auto",
		"custom_context":  map[string]any{"huge": strings.Repeat("x", 10000)},
	}))
	if err != nil {
		t.Fatal(err)
	}
	if withFormat.InputTokens <= plain.InputTokens || withFormat.ToolTokens <= 0 ||
		withFormat.Breakdown.Tools != withFormat.ToolTokens || withFormat.InputTokens < 2500 {
		t.Fatalf("schema/extension content was not conservatively counted: %+v", withFormat)
	}
	if sum := withFormat.Breakdown.System + withFormat.Breakdown.Tools + withFormat.Breakdown.Summary +
		withFormat.Breakdown.User + withFormat.Breakdown.Assistant + withFormat.Breakdown.ToolResults; sum != withFormat.InputTokens {
		t.Fatalf("breakdown sum %d != input_tokens %d", sum, withFormat.InputTokens)
	}

	// SupportsTools=false must reject tools, tool_choice and legacy functions.
	for name, fields := range map[string]map[string]json.RawMessage{
		"tools":         tokenizeFields(t, "text-model", messages, map[string]any{"tools": []any{map[string]any{"type": "function"}}}),
		"tool_choice":   tokenizeFields(t, "text-model", messages, map[string]any{"tool_choice": "auto"}),
		"functions":     tokenizeFields(t, "text-model", messages, map[string]any{"functions": []any{map[string]any{"name": "f"}}}),
		"function_call": tokenizeFields(t, "text-model", messages, map[string]any{"function_call": "auto"}),
	} {
		if _, err := estimator.Tokenize(text, fields); !errors.Is(err, metering.ErrUnsupportedTools) {
			t.Fatalf("%s on non-tool model should be rejected, got %v", name, err)
		}
	}
	// An empty tools array is not a capability request and remains valid.
	if _, err := estimator.Tokenize(text, tokenizeFields(t, "text-model", messages, map[string]any{"tools": []any{}})); err != nil {
		t.Fatalf("empty tools array should be accepted: %v", err)
	}
	// Caller-provided routing fields must never override server config.
	for _, key := range []string{"provider", "base_url", "api_key", "upstream_model"} {
		fields := tokenizeFields(t, "vision-model", messages, map[string]any{key: "caller-value"})
		if _, err := estimator.Tokenize(vision, fields); !errors.Is(err, metering.ErrInvalidRequest) {
			t.Fatalf("reserved field %s should be rejected, got %v", key, err)
		}
	}
}

func TestTokenizeMultimodalCapabilityAndErrors(t *testing.T) {
	estimator := newTestEstimator(t)
	vision := testModels()["vision-model"]
	textModel := testModels()["text-model"]
	textMsg := rawMessages(t, map[string]any{"role": "user", "content": "看图"})
	imageMsg := rawMessages(t, map[string]any{
		"role": "user",
		"content": []any{
			map[string]any{"type": "text", "text": "看图"},
			map[string]any{"type": "image_url", "image_url": map[string]any{"url": "data:image/png;base64," + string(make([]byte, 100000))}},
		},
	})
	baseline, err := estimator.Tokenize(vision, tokenizeFields(t, "vision-model", textMsg, nil))
	if err != nil {
		t.Fatal(err)
	}
	withImage, err := estimator.Tokenize(vision, tokenizeFields(t, "vision-model", imageMsg, nil))
	if err != nil {
		t.Fatal(err)
	}
	if withImage.InputTokens != baseline.InputTokens+1024 {
		t.Fatalf("image estimate mismatch: %d vs %d", withImage.InputTokens, baseline.InputTokens)
	}
	if withImage.Media.Images != 1 || withImage.Media.Tokens != 1024 || withImage.Media.Exact {
		t.Fatalf("unexpected media capability info: %+v", withImage.Media)
	}
	if !withImage.Estimated || withImage.EstimationMethod != "heuristic+fixed_media" {
		t.Fatalf("media estimation must be marked explicitly: %+v", withImage)
	}

	if _, err := estimator.Tokenize(textModel, tokenizeFields(t, "text-model", imageMsg, nil)); !errors.Is(err, metering.ErrUnsupportedMedia) {
		t.Fatalf("expected unsupported media error for text model, got %v", err)
	}
	if _, err := estimator.Tokenize(vision, tokenizeFields(t, "vision-model", rawMessages(t,
		map[string]any{"role": "user", "content": []any{map[string]any{"type": "input_audio"}}},
	), nil)); !errors.Is(err, metering.ErrUnsupportedMedia) {
		t.Fatalf("expected unsupported media error for audio, got %v", err)
	}
	if _, err := estimator.Tokenize(vision, tokenizeFields(t, "vision-model", rawMessages(t,
		map[string]any{"role": "user", "content": []any{map[string]any{"type": "unknown_media", "data": "x"}}},
	), nil)); !errors.Is(err, metering.ErrUnsupportedMedia) {
		t.Fatalf("unknown media block must not be silently dropped: %v", err)
	}
	if _, err := estimator.Tokenize(testModels()["unsupported-tokenizer"], tokenizeFields(t, "unsupported-tokenizer", textMsg, nil)); !errors.Is(err, metering.ErrUnsupportedTokenizer) {
		t.Fatalf("expected unsupported tokenizer, got %v", err)
	}
	if _, err := estimator.Tokenize(vision, map[string]json.RawMessage{"model": json.RawMessage(`"vision-model"`), "messages": json.RawMessage(`[{"role":`)}); !errors.Is(err, metering.ErrInvalidRequest) {
		t.Fatalf("expected invalid request, got %v", err)
	}
	if _, err := estimator.Tokenize(vision, map[string]json.RawMessage{"model": json.RawMessage(`"vision-model"`)}); !errors.Is(err, metering.ErrInvalidRequest) {
		t.Fatalf("missing messages must be rejected, got %v", err)
	}
	if _, err := estimator.Tokenize(vision, rawFields(t, `{"model":"vision-model","messages":null}`)); !errors.Is(err, metering.ErrInvalidRequest) {
		t.Fatalf("null messages must be rejected, got %v", err)
	}
	if _, err := estimator.Tokenize(vision, rawFields(t, `{"model":"vision-model","messages":[{"role":"user","content":"hi","category":"system"}]}`)); !errors.Is(err, metering.ErrInvalidRequest) {
		t.Fatalf("unknown category must be rejected, got %v", err)
	}
}

func TestTokenizeRequestLimits(t *testing.T) {
	estimator := newTestEstimator(t)
	vision := testModels()["vision-model"]
	messages := rawMessages(t, map[string]any{"role": "user", "content": "hi"})

	tooManyTools := make([]any, 129)
	for i := range tooManyTools {
		tooManyTools[i] = map[string]any{"type": "function", "function": map[string]any{"name": fmt.Sprintf("f%d", i)}}
	}
	if _, err := estimator.Tokenize(vision, tokenizeFields(t, "vision-model", messages, map[string]any{"tools": tooManyTools})); !errors.Is(err, metering.ErrInvalidRequest) {
		t.Fatalf("excessive tools must be rejected: %v", err)
	}
	tooManyMessages := make([]json.RawMessage, 4097)
	for i := range tooManyMessages {
		tooManyMessages[i] = json.RawMessage(`{"role":"user","content":"x"}`)
	}
	if _, err := estimator.Tokenize(vision, map[string]json.RawMessage{
		"model": json.RawMessage(`"vision-model"`), "messages": mustMarshal(t, tooManyMessages),
	}); !errors.Is(err, metering.ErrInvalidRequest) {
		t.Fatalf("excessive messages must be rejected: %v", err)
	}
	if _, err := estimator.Tokenize(vision, rawFields(t, `{"model":"vision-model","messages":[{"role":"user","content":"hi"}],"tools":"bad"}`)); !errors.Is(err, metering.ErrInvalidRequest) {
		t.Fatalf("invalid tools shape must be rejected: %v", err)
	}
}

func mustMarshal(t *testing.T, value any) json.RawMessage {
	t.Helper()
	data, err := json.Marshal(value)
	if err != nil {
		t.Fatal(err)
	}
	return data
}

func TestEstimateOutput(t *testing.T) {
	estimator := newTestEstimator(t)
	vision := testModels()["vision-model"]
	base, err := estimator.EstimateOutput(vision, "最终回答", "", "")
	if err != nil {
		t.Fatal(err)
	}
	withReasoning, err := estimator.EstimateOutput(vision, "最终回答", "内部推理内容", "")
	if err != nil {
		t.Fatal(err)
	}
	withTools, err := estimator.EstimateOutput(vision, "最终回答", "", `[{"name":"lookup","arguments":"{}"}]`)
	if err != nil {
		t.Fatal(err)
	}
	if withReasoning <= base || withTools <= base {
		t.Fatalf("output fields were not counted: base=%d reasoning=%d tools=%d", base, withReasoning, withTools)
	}
	if _, err := estimator.EstimateOutput(testModels()["unsupported-tokenizer"], "x", "", ""); !errors.Is(err, metering.ErrUnsupportedTokenizer) {
		t.Fatalf("expected unsupported tokenizer, got %v", err)
	}
}

func TestInputBudgetAndValidation(t *testing.T) {
	estimator := newTestEstimator(t)
	visionBudget, err := estimator.InputBudget(testModels()["vision-model"])
	if err != nil {
		t.Fatal(err)
	}
	if visionBudget != 6758 {
		t.Fatalf("unexpected vision input_budget: %d", visionBudget)
	}
	textBudget, err := estimator.InputBudget(testModels()["text-model"])
	if err != nil || textBudget != 3379 {
		t.Fatalf("unexpected text input_budget: %d %v", textBudget, err)
	}
	result, err := estimator.Tokenize(testModels()["vision-model"], tokenizeFields(t, "vision-model", rawMessages(t,
		map[string]any{"role": "user", "content": "hi"},
	), nil))
	if err != nil {
		t.Fatal(err)
	}
	if result.InputBudget != visionBudget {
		t.Fatalf("tokenize input_budget mismatch: %d vs %d", result.InputBudget, visionBudget)
	}
	for _, ratio := range []float64{0, -0.1, 1, 1.5} {
		if _, err := metering.NewTokenEstimator(ratio); err == nil || !strings.Contains(err.Error(), "safety ratio") {
			t.Fatalf("ratio %v: expected safety ratio error, got %v", ratio, err)
		}
	}
	if _, err := estimator.InputBudget(config.ModelSpec{Provider: "p", ContextWindow: 1000, MaxOutputTokens: 960, Tokenizer: "heuristic"}); err == nil || !strings.Contains(err.Error(), "input_budget") {
		t.Fatalf("expected input_budget error, got %v", err)
	}
}

func TestTokenizeBreakdown(t *testing.T) {
	estimator := newTestEstimator(t)
	vision := testModels()["vision-model"]
	toolDef := rawMessages(t, map[string]any{
		"type": "function",
		"function": map[string]any{
			"name": "read_file", "description": "读取文件", "parameters": map[string]any{"type": "object"},
		},
	})
	plainMessages := rawMessages(t,
		map[string]any{"role": "system", "content": "系统提示"},
		map[string]any{"role": "user", "content": "历史摘要内容"},
		map[string]any{"role": "user", "content": "当前问题"},
		map[string]any{"role": "assistant", "content": "回答", "tool_calls": []any{
			map[string]any{"id": "c1", "type": "function", "function": map[string]any{"name": "read_file", "arguments": "{}"}},
		}},
		map[string]any{"role": "tool", "content": "工具结果", "tool_call_id": "c1"},
	)
	tools := make([]any, 0, len(toolDef))
	for _, tool := range toolDef {
		var object any
		if err := json.Unmarshal(tool, &object); err != nil {
			t.Fatal(err)
		}
		tools = append(tools, object)
	}
	result, err := estimator.Tokenize(vision, tokenizeFields(t, "vision-model", plainMessages, map[string]any{"tools": tools}))
	if err != nil {
		t.Fatal(err)
	}
	if result.Breakdown.Tools != result.ToolTokens || result.Breakdown.Summary != 0 {
		t.Fatalf("unexpected breakdown: %+v", result.Breakdown)
	}
	if result.Breakdown.System != result.MessageTokens[0] || result.Breakdown.Assistant != result.MessageTokens[3] ||
		result.Breakdown.ToolResults != result.MessageTokens[4] {
		t.Fatalf("role buckets do not match message tokens: %+v %v", result.Breakdown, result.MessageTokens)
	}
	if result.Breakdown.User != result.MessageTokens[1]+result.MessageTokens[2] {
		t.Fatalf("user bucket should sum both user messages: %+v", result.Breakdown)
	}
	sum := result.Breakdown.System + result.Breakdown.Tools + result.Breakdown.Summary + result.Breakdown.User +
		result.Breakdown.Assistant + result.Breakdown.ToolResults
	if sum != result.InputTokens {
		t.Fatalf("breakdown sum %d != input_tokens %d", sum, result.InputTokens)
	}

	withCategoryMessages := rawMessages(t,
		map[string]any{"role": "system", "content": "系统提示"},
		map[string]any{"role": "user", "content": "历史摘要内容", "category": "summary"},
		map[string]any{"role": "user", "content": "当前问题"},
		map[string]any{"role": "assistant", "content": "回答", "tool_calls": []any{
			map[string]any{"id": "c1", "type": "function", "function": map[string]any{"name": "read_file", "arguments": "{}"}},
		}},
		map[string]any{"role": "tool", "content": "工具结果", "tool_call_id": "c1"},
	)
	categorized, err := estimator.Tokenize(vision, tokenizeFields(t, "vision-model", withCategoryMessages, map[string]any{"tools": tools}))
	if err != nil {
		t.Fatal(err)
	}
	if categorized.InputTokens != result.InputTokens ||
		categorized.Breakdown.Summary != categorized.MessageTokens[1] ||
		categorized.Breakdown.User != result.Breakdown.User-result.MessageTokens[1] {
		t.Fatalf("category changed classification: %+v vs %+v", categorized.Breakdown, result.Breakdown)
	}
}
