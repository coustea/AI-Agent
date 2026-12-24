// token_test.go 校验输入 Token 估算（消息结构、工具定义、多模态与请求上限）、输出估算、
// 上下文预算与响应头编码，并提供 metering_test 共享的 JSON 测试辅助函数。
package metering_test

import (
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"strings"
	"testing"

	"github.com/coustea/ModelGate/internal/metering"
)

// rawMessages 将测试中的 Go map 逐个序列化为原始 JSON 消息片段，
// 避免手写转义字符串；非法值直接使当前测试失败。
func rawMessages(t *testing.T, messages ...map[string]any) []json.RawMessage {
	t.Helper()
	// 预分配容量并按输入顺序返回，保持消息顺序与调用方一致。
	out := make([]json.RawMessage, 0, len(messages))
	for _, message := range messages {
		// 单条消息序列化失败即终止，防止构造出静默缺失消息的测试输入。
		data, err := json.Marshal(message)
		if err != nil {
			t.Fatal(err)
		}
		// 原始字节直接作为 RawMessage 保留，模拟解码后的请求片段。
		out = append(out, data)
	}
	return out
}

// inputFields 组装输入估算契约，只写入 messages 与可选的 tools、tool_choice。
func inputFields(t *testing.T, messages []json.RawMessage, extra map[string]any) metering.Input {
	t.Helper()
	// 以调用方消息作为规范化输入基础，extra 仅补充可选的 tools/tool_choice。
	input := metering.Input{Messages: messages}
	if tools, ok := extra["tools"]; ok {
		// 工具用通用结构传入，序列化后再解码为 RawMessage 列表以模拟 wire JSON 形状。
		data, err := json.Marshal(tools)
		if err != nil {
			t.Fatal(err)
		}
		// 反序列化到 []json.RawMessage，保留每个工具定义的原始 JSON。
		if err := json.Unmarshal(data, &input.Tools); err != nil {
			t.Fatal(err)
		}
	}
	if choice, ok := extra["tool_choice"]; ok {
		// tool_choice 直接保留序列化后的原始 JSON，测试其与 tools 同时存在时的预算行为。
		data, err := json.Marshal(choice)
		if err != nil {
			t.Fatal(err)
		}
		input.ToolChoice = data
	}
	return input
}

// rawFields 将完整 JSON 响应体解析为顶层字段到原始字节的映射，
// 供 ResolveCompletionUsage 等按原始字段读取的测试使用；非法 JSON 直接失败。
func rawFields(t *testing.T, body string) map[string]json.RawMessage {
	t.Helper()
	// 使用 RawMessage 保留每个顶层字段原文，模拟响应解析后的字段表。
	var fields map[string]json.RawMessage
	// 响应体必须是合法 JSON，否则测试夹具本身错误。
	if err := json.Unmarshal([]byte(body), &fields); err != nil {
		t.Fatal(err)
	}
	return fields
}

// TestEstimateInputBreakdownHeuristicAndMessageStructures 验证输入估算的启发式基线：
// 非空中文文本产生正估算且同输入确定，字符串与文本块等价，tool_calls/tool 结果与 tools 定义都计入。
func TestEstimateInputBreakdownHeuristicAndMessageStructures(t *testing.T) {
	// 构造包含中文 system 与 user 的消息，覆盖非 ASCII 按 rune 估算路径。
	messages := rawMessages(t,
		map[string]any{"role": "system", "content": "你是一个 AI 助手"},
		map[string]any{"role": "user", "content": "解释 Go GMP 调度模型"},
	)
	first, _, err := metering.EstimateInputBreakdown(inputFields(t, messages, nil))
	if err != nil {
		t.Fatal(err)
	}
	// 非空消息零估算会让上下文预算失效。
	if first <= 0 {
		t.Fatalf("expected positive input estimate, got %d", first)
	}
	second, _, err := metering.EstimateInputBreakdown(inputFields(t, messages, nil))
	if err != nil {
		t.Fatal(err)
	}
	// 同一输入重复估算必须一致，保证纯函数确定性且不依赖外部 tokenizer 状态。
	if second != first {
		t.Fatalf("same text under same tokenizer should match: %d vs %d", second, first)
	}

	// 字符串内容与等值的文本块数组应产生相同 Token 数，验证内容归一化不重复计数。
	plain := inputFields(t, rawMessages(t, map[string]any{"role": "user", "content": "hello world"}), nil)
	array := inputFields(t, rawMessages(t, map[string]any{"role": "user", "content": []any{
		map[string]any{"type": "text", "text": "hello "},
		map[string]any{"type": "text", "text": "world"},
	}}), nil)
	a, _, err := metering.EstimateInputBreakdown(plain)
	if err != nil {
		t.Fatal(err)
	}
	b, _, err := metering.EstimateInputBreakdown(array)
	if err != nil {
		t.Fatal(err)
	}
	// 文本块拼接后与纯字符串完全一致，任何差异都说明块结构被额外计入或文本丢失。
	if a != b {
		t.Fatalf("plain text and text blocks differ: %d vs %d", a, b)
	}

	// assistant 的 tool_calls 与随后的 tool 结果消息应把函数名、参数与结果计入输入。
	toolCall := inputFields(t, rawMessages(t,
		map[string]any{
			"role": "assistant", "content": "",
			"tool_calls": []any{map[string]any{
				"id": "c1", "type": "function",
				"function": map[string]any{"name": "lookup", "arguments": `{"topic":"gmp"}`},
			}},
		},
		map[string]any{"role": "tool", "tool_call_id": "c1", "name": "lookup", "content": "结果"},
	), nil)
	withTool, _, err := metering.EstimateInputBreakdown(toolCall)
	if err != nil {
		t.Fatal(err)
	}
	// 相对纯文本基线必须增加，防止工具调用字段被静默忽略。
	if withTool <= a {
		t.Fatalf("tool call fields not counted: %d vs %d", withTool, a)
	}

	// 带描述与 parameters schema 的工具定义属于发往上游的上下文。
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
	withTools, _, err := metering.EstimateInputBreakdown(inputFields(t, rawMessages(t,
		map[string]any{"role": "user", "content": "hello world"},
	), map[string]any{"tools": []any{toolDef}}))
	if err != nil {
		t.Fatal(err)
	}
	// 工具定义 JSON 必须增加估算，遗漏会低估请求预算。
	if withTools <= a {
		t.Fatalf("tool definition tokens not added: %d vs %d", withTools, a)
	}
}

// TestEstimateInputBreakdownCompiledContextFields 验证估算只统计规范化输入中的上下文承载字段：
// messages、tools 与伴随 tools 的 tool_choice；没有 tools 时 tool_choice 不参与预算。
func TestEstimateInputBreakdownCompiledContextFields(t *testing.T) {
	// 仅有用户消息的基线估算。
	messages := rawMessages(t, map[string]any{"role": "user", "content": "hi"})
	plain, _, err := metering.EstimateInputBreakdown(inputFields(t, messages, nil))
	if err != nil {
		t.Fatal(err)
	}
	// 最小 function 工具定义，用于验证 tools 增加预算。
	tool := map[string]any{"type": "function", "function": map[string]any{"name": "lookup"}}
	// 加入 tools 后估算必须高于基线。
	withTools, _, err := metering.EstimateInputBreakdown(inputFields(t, messages, map[string]any{"tools": []any{tool}}))
	if err != nil {
		t.Fatal(err)
	}
	// 同时提供 tools 与 tool_choice，两者都要计入编译后的输入上下文。
	withChoice, _, err := metering.EstimateInputBreakdown(inputFields(t, messages, map[string]any{
		"tools": []any{tool}, "tool_choice": "auto",
	}))
	if err != nil {
		t.Fatal(err)
	}
	// tools 与 tool_choice 都应有正贡献，严格递增可排除两者混算或遗漏。
	if withTools <= plain || withChoice <= withTools {
		t.Fatalf("tools and tool_choice should be counted: plain=%d tools=%d choice=%d", plain, withTools, withChoice)
	}
	// tool_choice 脱离 tools 不会被编译进请求，因此不应影响输入预算。
	choiceOnly, _, err := metering.EstimateInputBreakdown(inputFields(t, messages, map[string]any{"tool_choice": "auto"}))
	if err != nil {
		t.Fatal(err)
	}
	// 单独 tool_choice 必须与基线相等，防止无关生成控制字段抬高输入预算。
	if choiceOnly != plain {
		t.Fatalf("tool_choice without tools is not part of compiled input: plain=%d got=%d", plain, choiceOnly)
	}
}

// TestEstimateInputBreakdownMultimodalAndErrors 验证多模态估算与失败契约：
// 图片按固定 1024 Token 计且不随 data URI 体积膨胀，音频/未知块返回 ErrUnsupportedMedia，
// 非法消息返回 ErrInvalidRequest，未知文本块扩展字段保守计数且错误分类不被静默吞掉。
func TestEstimateInputBreakdownMultimodalAndErrors(t *testing.T) {
	// 文本基线消息。
	textMsg := rawMessages(t, map[string]any{"role": "user", "content": "看图"})
	// 同文本加图片块，data URI 故意嵌入巨大载荷，验证按固定图片 Token 而非字符数计费。
	imageMsg := rawMessages(t, map[string]any{
		"role": "user",
		"content": []any{
			map[string]any{"type": "text", "text": "看图"},
			map[string]any{"type": "image_url", "image_url": map[string]any{"url": "data:image/png;base64," + string(make([]byte, 100000))}},
		},
	})
	baseline, _, err := metering.EstimateInputBreakdown(inputFields(t, textMsg, nil))
	if err != nil {
		t.Fatal(err)
	}
	withImage, _, err := metering.EstimateInputBreakdown(inputFields(t, imageMsg, nil))
	if err != nil {
		t.Fatal(err)
	}
	// 图片块固定增加 1024，巨大 data URI 载荷不得额外膨胀预算。
	if withImage != baseline+1024 {
		t.Fatalf("image estimate mismatch: %d vs %d", withImage, baseline)
	}

	// 音频块没有可靠估算口径，必须返回 ErrUnsupportedMedia 而不是零成本通过。
	if _, _, err := metering.EstimateInputBreakdown(inputFields(t, rawMessages(t,
		map[string]any{"role": "user", "content": []any{map[string]any{"type": "input_audio"}}},
	), nil)); !errors.Is(err, metering.ErrUnsupportedMedia) {
		t.Fatalf("expected unsupported media error for audio, got %v", err)
	}
	// 未知媒体类型同样拒绝，防止静默丢弃内容。
	if _, _, err := metering.EstimateInputBreakdown(inputFields(t, rawMessages(t,
		map[string]any{"role": "user", "content": []any{map[string]any{"type": "unknown_media", "data": "x"}}},
	), nil)); !errors.Is(err, metering.ErrUnsupportedMedia) {
		t.Fatalf("unknown media block must not be silently dropped: %v", err)
	}
	// text 块字段类型错误属于请求非法，返回 ErrInvalidRequest。
	if _, _, err := metering.EstimateInputBreakdown(inputFields(t, rawMessages(t,
		map[string]any{"role": "user", "content": []any{map[string]any{"type": "text", "text": 123}}},
	), nil)); !errors.Is(err, metering.ErrInvalidRequest) {
		t.Fatalf("non-string text block text must be rejected: %v", err)
	}
	// 仅含一个 text 块的基线请求。
	baseText := inputFields(t, rawMessages(t, map[string]any{
		"role": "user", "content": []any{map[string]any{"type": "text", "text": "hi"}},
	}), nil)
	baseEstimate, _, err := metering.EstimateInputBreakdown(baseText)
	if err != nil {
		t.Fatal(err)
	}
	// 添加未知 metadata 字段，未知块字段必须保守计入，不能成为绕过预算的旁路。
	extraText := inputFields(t, rawMessages(t, map[string]any{
		"role": "user", "content": []any{map[string]any{
			"type": "text", "text": "hi", "metadata": strings.Repeat("x", 4096),
		}},
	}), nil)
	extraEstimate, _, err := metering.EstimateInputBreakdown(extraText)
	// 额外字段必须提高估算，且合法请求不能因额外字段报错。
	if err != nil || extraEstimate <= baseEstimate {
		t.Fatalf("unknown text block field must be counted conservatively: base=%d extra=%d err=%v",
			baseEstimate, extraEstimate, err)
	}
	// 截断的消息 JSON 必须返回 ErrInvalidRequest，不能跳过该消息。
	if _, _, err := metering.EstimateInputBreakdown(metering.Input{Messages: []json.RawMessage{json.RawMessage(`{"role":`)}}); !errors.Is(err, metering.ErrInvalidRequest) {
		t.Fatalf("expected invalid request, got %v", err)
	}
	// Messages 为 nil 缺少必填输入，必须拒绝。
	if _, _, err := metering.EstimateInputBreakdown(metering.Input{}); !errors.Is(err, metering.ErrInvalidRequest) {
		t.Fatalf("missing messages must be rejected, got %v", err)
	}
	// category 仅允许 summary，未知分类属于非法请求。
	if _, _, err := metering.EstimateInputBreakdown(metering.Input{Messages: []json.RawMessage{
		json.RawMessage(`{"role":"user","content":"hi","category":"system"}`),
	}}); !errors.Is(err, metering.ErrInvalidRequest) {
		t.Fatalf("unknown category must be rejected, got %v", err)
	}
}

// TestEstimateInputBreakdownRequestLimits 验证输入数量与结构上限：
// 超过 maxInputTools(128)/maxInputMessages(4096) 及非对象 tools 条目均返回 ErrInvalidRequest。
func TestEstimateInputBreakdownRequestLimits(t *testing.T) {
	// 最小合法用户消息，隔离上限检查与内容错误。
	messages := rawMessages(t, map[string]any{"role": "user", "content": "hi"})

	// 构造 129 个工具定义，越过 maxInputTools=128。
	tooManyTools := make([]any, 129)
	for i := range tooManyTools {
		tooManyTools[i] = map[string]any{"type": "function", "function": map[string]any{"name": fmt.Sprintf("f%d", i)}}
	}
	// 超限工具必须在估算前拒绝，避免解析开销失控。
	if _, _, err := metering.EstimateInputBreakdown(inputFields(t, messages, map[string]any{"tools": tooManyTools})); !errors.Is(err, metering.ErrInvalidRequest) {
		t.Fatalf("excessive tools must be rejected: %v", err)
	}
	// 构造 4097 条合法消息，越过 maxInputMessages=4096。
	tooManyMessages := make([]json.RawMessage, 4097)
	for i := range tooManyMessages {
		tooManyMessages[i] = json.RawMessage(`{"role":"user","content":"x"}`)
	}
	// 超限消息数量必须拒绝，且不进入逐条内容解析。
	if _, _, err := metering.EstimateInputBreakdown(metering.Input{Messages: tooManyMessages}); !errors.Is(err, metering.ErrInvalidRequest) {
		t.Fatalf("excessive messages must be rejected: %v", err)
	}
	// tools 元素必须是 JSON 对象；字符串元素即使数量合法也必须拒绝。
	if _, _, err := metering.EstimateInputBreakdown(metering.Input{
		Messages: messages, Tools: []json.RawMessage{json.RawMessage(`"bad"`)},
	}); !errors.Is(err, metering.ErrInvalidRequest) {
		t.Fatalf("invalid tools shape must be rejected: %v", err)
	}
}

// TestEstimateOutputTokens 验证单 choice 输出估算：消息固定开销之上，
// content、reasoning 与规范工具调用 JSON 各自计入，非空字段都会提高估算值。
func TestEstimateOutputTokens(t *testing.T) {
	// 仅含最终回答作为基线，包含 assistant 固定开销。
	base := metering.EstimateOutputTokens("最终回答", "", "")
	// 追加非 ASCII 内部推理文本，应单独增加 Token。
	withReasoning := metering.EstimateOutputTokens("最终回答", "内部推理内容", "")
	// 追加工具调用 JSON 字符串，应计入输出估算。
	withTools := metering.EstimateOutputTokens("最终回答", "", `[{"name":"lookup","arguments":"{}"}]`)
	// 任一附加字段未增加估算都会低估输出费用，必须失败。
	if withReasoning <= base || withTools <= base {
		t.Fatalf("output fields were not counted: base=%d reasoning=%d tools=%d", base, withReasoning, withTools)
	}
}

// TestContextBudgetAndFacts 验证上下文预算公式与边界、ContextFacts 响应头编码，
// 以及非法或未启用预算时 WriteHeader 不写出残缺上下文头。
func TestContextBudgetAndFacts(t *testing.T) {
	// input_budget = int(8192*(1-0.05)) - 1024 = 6758，验证安全比例向下取整与输出预留。
	budget, err := metering.NewContextBudget(8192, 1024, 0.05)
	if err != nil {
		t.Fatal(err)
	}
	// 输入估算 120 原样带入事实，预算与窗口来自模型目录与安全比例。
	facts := budget.FactsWithBreakdown(120, metering.ContextBreakdown{})
	// 响应侧上下文事实必须使用外部协议字段对应的三个值。
	if facts.InputTokens != 120 || facts.InputBudget != 6758 || facts.ContextWindow != 8192 {
		t.Fatalf("unexpected context facts: %+v", facts)
	}
	// 边界判断严格大于预算：6758 允许、6759 拒绝。
	if budget.Exceeds(6758) || !budget.Exceeds(6759) {
		t.Fatalf("unexpected budget boundary: %+v", budget)
	}

	// 第二组参数验证公式由输入推导而非固定常量，并允许 0 输入事实。
	second, err := metering.NewContextBudget(4096, 512, 0.05)
	// int(4096*0.95)-512 = 3379，零输入时的上下文事实也必须返回该预算。
	if err != nil || second.FactsWithBreakdown(0, metering.ContextBreakdown{}).InputBudget != 3379 {
		t.Fatalf("unexpected second input budget: %+v %v", second.FactsWithBreakdown(0, metering.ContextBreakdown{}), err)
	}
	// 1000*0.95 - 960 <= 0：预算非正必须在构造时带 input_budget 字段名失败。
	if _, err := metering.NewContextBudget(1000, 960, 0.05); err == nil || !strings.Contains(err.Error(), "input_budget") {
		t.Fatalf("expected input_budget error, got %v", err)
	}

	// 有效事实写入 X-ModelGate-Context 响应头，头值为 JSON 编码的 ContextFacts。
	header := http.Header{}
	facts.WriteHeader(header)
	encoded := header.Get("X-ModelGate-Context")
	var decoded metering.ContextFacts
	// 反序列化后必须与原始事实字段一致；Breakdown 是指针，按值比较避免地址不同误判。
	if err := json.Unmarshal([]byte(encoded), &decoded); err != nil ||
		decoded.InputTokens != facts.InputTokens || decoded.InputBudget != facts.InputBudget ||
		decoded.ContextWindow != facts.ContextWindow || decoded.Breakdown == nil ||
		*decoded.Breakdown != *facts.Breakdown {
		t.Fatalf("unexpected context header: %q %v", encoded, err)
	}
	// InputBudget/ContextWindow 为零表示未启用预算，WriteHeader 不得写出部分字段。
	invalid := http.Header{}
	metering.ContextFacts{InputTokens: 1}.WriteHeader(invalid)
	// 无预算时不写 X-ModelGate-Context，避免客户端误读残缺上下文信息。
	if invalid.Get("X-ModelGate-Context") != "" {
		t.Fatalf("invalid context facts must not be written: %q", invalid.Get("X-ModelGate-Context"))
	}
}

// TestEstimateInputBreakdown 验证 6 类分桶与总 Token 数严格一致，且 summary 优先按 category 归类。
func TestEstimateInputBreakdown(t *testing.T) {
	input := metering.Input{
		Messages: []json.RawMessage{
			json.RawMessage(`{"role":"system","content":"system prompt"}`),
			json.RawMessage(`{"role":"user","category":"summary","content":"earlier summary"}`),
			json.RawMessage(`{"role":"user","content":"hello world"}`),
			json.RawMessage(`{"role":"assistant","content":"let me check","tool_calls":[{"id":"c1","type":"function","function":{"name":"ls","arguments":"{}"}}]}`),
			json.RawMessage(`{"role":"tool","tool_call_id":"c1","content":"file.txt"}`),
		},
		Tools: []json.RawMessage{
			json.RawMessage(`{"type":"function","function":{"name":"ls","parameters":{"type":"object"}}}`),
		},
	}
	total, breakdown, err := metering.EstimateInputBreakdown(input)
	if err != nil {
		t.Fatal(err)
	}
	sum := breakdown.System + breakdown.Tools + breakdown.Summary + breakdown.User + breakdown.Assistant + breakdown.ToolResults
	if sum != total {
		t.Fatalf("breakdown sum %d != total %d: %+v", sum, total, breakdown)
	}
	if breakdown.System <= 0 || breakdown.Tools <= 0 || breakdown.Summary <= 0 || breakdown.User <= 0 || breakdown.Assistant <= 0 || breakdown.ToolResults <= 0 {
		t.Fatalf("expected all buckets > 0: %+v", breakdown)
	}
}
