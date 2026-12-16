package token_test

import (
	"encoding/json"
	"errors"
	"testing"

	"github.com/coustea/ModelGate/internal/config"
	"github.com/coustea/ModelGate/internal/token"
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

func TestTokenizeDifferentModelsAndSpecs(t *testing.T) {
	service := token.NewService(testModels())
	req := token.TokenizeRequest{
		Model: "vision-model",
		Messages: rawMessages(t,
			map[string]any{"role": "system", "content": "你是一个 AI 助手"},
			map[string]any{"role": "user", "content": "解释 Go GMP 调度模型"},
		),
	}
	vision, err := service.Tokenize(req)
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

	req.Model = "text-model"
	text, err := service.Tokenize(req)
	if err != nil {
		t.Fatal(err)
	}
	if text.ContextWindow != 4096 || text.MaxOutputTokens != 512 {
		t.Fatalf("model spec was not switched: %+v", text)
	}
	if text.InputTokens != vision.InputTokens {
		t.Fatalf("same messages under same tokenizer should match: %d vs %d", text.InputTokens, vision.InputTokens)
	}
}

func TestTokenizeMessageStructuresAndTools(t *testing.T) {
	service := token.NewService(testModels())
	stringContent := token.TokenizeRequest{
		Model:    "vision-model",
		Messages: rawMessages(t, map[string]any{"role": "user", "content": "hello world"}),
	}
	arrayContent := token.TokenizeRequest{
		Model: "vision-model",
		Messages: rawMessages(t, map[string]any{
			"role": "user",
			"content": []any{
				map[string]any{"type": "text", "text": "hello "},
				map[string]any{"type": "text", "text": "world"},
			},
		}),
	}
	a, err := service.Tokenize(stringContent)
	if err != nil {
		t.Fatal(err)
	}
	b, err := service.Tokenize(arrayContent)
	if err != nil {
		t.Fatal(err)
	}
	if a.InputTokens != b.InputTokens {
		t.Fatalf("plain text and text blocks differ: %d vs %d", a.InputTokens, b.InputTokens)
	}

	toolCall := token.TokenizeRequest{
		Model: "vision-model",
		Messages: rawMessages(t,
			map[string]any{
				"role": "assistant", "content": "",
				"tool_calls": []any{map[string]any{
					"id": "c1", "type": "function",
					"function": map[string]any{"name": "lookup", "arguments": `{"topic":"gmp"}`},
				}},
			},
			map[string]any{"role": "tool", "tool_call_id": "c1", "name": "lookup", "content": "结果"},
		),
	}
	plain := token.TokenizeRequest{
		Model:    "vision-model",
		Messages: rawMessages(t, map[string]any{"role": "assistant", "content": "结果"}),
	}
	withTool, err := service.Tokenize(toolCall)
	if err != nil {
		t.Fatal(err)
	}
	withoutTool, err := service.Tokenize(plain)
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
	toolDefRaw, _ := json.Marshal(toolDef)
	withToolsReq := stringContent
	withToolsReq.Tools = []json.RawMessage{toolDefRaw}
	withTools, err := service.Tokenize(withToolsReq)
	if err != nil {
		t.Fatal(err)
	}
	if withTools.ToolTokens <= 0 || withTools.InputTokens != a.InputTokens+withTools.ToolTokens {
		t.Fatalf("tool definition tokens not added: %+v", withTools)
	}
}

func TestTokenizeMultimodalCapabilityAndErrors(t *testing.T) {
	service := token.NewService(testModels())
	textMsg := rawMessages(t, map[string]any{"role": "user", "content": "看图"})
	imageMsg := rawMessages(t, map[string]any{
		"role": "user",
		"content": []any{
			map[string]any{"type": "text", "text": "看图"},
			map[string]any{"type": "image_url", "image_url": map[string]any{"url": "data:image/png;base64," + string(make([]byte, 100000))}},
		},
	})
	baseline, err := service.Tokenize(token.TokenizeRequest{Model: "vision-model", Messages: textMsg})
	if err != nil {
		t.Fatal(err)
	}
	withImage, err := service.Tokenize(token.TokenizeRequest{Model: "vision-model", Messages: imageMsg})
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

	if _, err := service.Tokenize(token.TokenizeRequest{Model: "text-model", Messages: imageMsg}); !errors.Is(err, token.ErrUnsupportedMedia) {
		t.Fatalf("expected unsupported media error for text model, got %v", err)
	}
	if _, err := service.Tokenize(token.TokenizeRequest{
		Model: "vision-model",
		Messages: rawMessages(t, map[string]any{
			"role":    "user",
			"content": []any{map[string]any{"type": "input_audio"}},
		}),
	}); !errors.Is(err, token.ErrUnsupportedMedia) {
		t.Fatalf("expected unsupported media error for audio, got %v", err)
	}
	if _, err := service.Tokenize(token.TokenizeRequest{Model: "missing", Messages: textMsg}); !errors.Is(err, token.ErrModelNotFound) {
		t.Fatalf("expected model not found, got %v", err)
	}
	if _, err := service.Tokenize(token.TokenizeRequest{Model: "unsupported-tokenizer", Messages: textMsg}); !errors.Is(err, token.ErrUnsupportedTokenizer) {
		t.Fatalf("expected unsupported tokenizer, got %v", err)
	}
	if _, err := service.Tokenize(token.TokenizeRequest{
		Model: "vision-model", Messages: []json.RawMessage{json.RawMessage(`{"role":`)},
	}); !errors.Is(err, token.ErrInvalidRequest) {
		t.Fatalf("expected invalid request, got %v", err)
	}
	if _, err := service.Spec("missing"); !errors.Is(err, token.ErrModelNotFound) {
		t.Fatalf("expected spec model not found, got %v", err)
	}
}

func TestEstimateOutput(t *testing.T) {
	service := token.NewService(testModels())
	base, err := service.EstimateOutput("vision-model", "最终回答", "", "")
	if err != nil {
		t.Fatal(err)
	}
	withReasoning, err := service.EstimateOutput("vision-model", "最终回答", "内部推理内容", "")
	if err != nil {
		t.Fatal(err)
	}
	withTools, err := service.EstimateOutput("vision-model", "最终回答", "", `[{"name":"lookup","arguments":"{}"}]`)
	if err != nil {
		t.Fatal(err)
	}
	if withReasoning <= base || withTools <= base {
		t.Fatalf("output fields were not counted: base=%d reasoning=%d tools=%d", base, withReasoning, withTools)
	}
	if _, err := service.EstimateOutput("unsupported-tokenizer", "x", "", ""); !errors.Is(err, token.ErrUnsupportedTokenizer) {
		t.Fatalf("expected unsupported tokenizer, got %v", err)
	}
}
