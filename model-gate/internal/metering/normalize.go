// normalize.go 负责把不同供应商的 Usage 字段归一化为统一结构，并构造估算 Usage。
package metering

import (
	"bytes"
	"encoding/json"

	"github.com/coustea/ModelGate/internal/database"
)

// UsageCounts 保存归一化后的 Token 计数，记录与响应共用同一结果。
type UsageCounts struct {
	InputTokens     int64
	OutputTokens    int64
	TotalTokens     int64
	CachedTokens    int64
	ReasoningTokens int64
}

// NormalizeProviderUsage 将供应商 usage 归一化为统一结构。
// 缓存字段优先标准 prompt_tokens_details.cached_tokens（合法 0 不回退），
// 其次按固定顺序取第一个合法供应商字段，绝不相加，最终截断到 input_tokens。
// 必须同时具备合法的输入与输出计数，避免把残缺的供应商统计冒充完整 Usage。
// reasoning_tokens 只读取供应商明确给出的明细字段，并截断到 output_tokens。
func NormalizeProviderUsage(raw json.RawMessage) (map[string]any, UsageCounts, bool) {
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.UseNumber()
	var value map[string]any
	if err := decoder.Decode(&value); err != nil || value == nil {
		return nil, UsageCounts{}, false
	}
	input, hasInput := usageInt(value, "prompt_tokens", "input_tokens")
	output, hasOutput := usageInt(value, "completion_tokens", "output_tokens")
	if !hasInput || !hasOutput {
		return nil, UsageCounts{}, false
	}
	cached := normalizedCachedTokens(value)
	if cached > input {
		cached = input
	}
	value["prompt_tokens"] = input
	value["completion_tokens"] = output
	value["total_tokens"] = input + output
	// 保留下方明细字段，仅把标准缓存字段改写为归一化后的合法值。
	details := map[string]any{}
	if existing, ok := value["prompt_tokens_details"].(map[string]any); ok {
		for key, item := range existing {
			details[key] = item
		}
	}
	details["cached_tokens"] = cached
	value["prompt_tokens_details"] = details
	reasoning := normalizedReasoningTokens(value)
	if reasoning > output {
		reasoning = output
	}
	value["reasoning_tokens"] = reasoning
	completionDetails := map[string]any{}
	if existing, ok := value["completion_tokens_details"].(map[string]any); ok {
		for key, item := range existing {
			completionDetails[key] = item
		}
	}
	completionDetails["reasoning_tokens"] = reasoning
	value["completion_tokens_details"] = completionDetails
	value["usage_source"] = database.UsageSourceProvider
	return value, UsageCounts{
		InputTokens: input, OutputTokens: output, TotalTokens: input + output,
		CachedTokens: cached, ReasoningTokens: reasoning,
	}, true
}

// normalizedCachedTokens 按固定优先级提取缓存 Token：
// 1) prompt_tokens_details.cached_tokens；2) input_tokens_details.cached_tokens；
// 3) prompt_cache_hit_tokens；4) cache_read_input_tokens；5) cache_read。
// 第一个合法值即为结果（包括 0），绝不累加多个字段，无效值仅被忽略。
func normalizedCachedTokens(value map[string]any) int64 {
	if details, ok := value["prompt_tokens_details"].(map[string]any); ok {
		if cached, ok := usageTokenCount(details["cached_tokens"]); ok {
			return cached
		}
	}
	if details, ok := value["input_tokens_details"].(map[string]any); ok {
		if cached, ok := usageTokenCount(details["cached_tokens"]); ok {
			return cached
		}
	}
	for _, key := range []string{"prompt_cache_hit_tokens", "cache_read_input_tokens", "cache_read"} {
		if cached, ok := usageTokenCount(value[key]); ok {
			return cached
		}
	}
	return 0
}

// normalizedReasoningTokens 读取供应商明确提供的 reasoning 明细，绝不根据
// 推理文本推算。优先级：标准 completion_tokens_details、output_tokens_details、
// 顶层 reasoning_tokens；只取第一个合法非负整数。
func normalizedReasoningTokens(value map[string]any) int64 {
	for _, key := range []string{"completion_tokens_details", "output_tokens_details"} {
		if details, ok := value[key].(map[string]any); ok {
			if reasoning, ok := usageTokenCount(details["reasoning_tokens"]); ok {
				return reasoning
			}
		}
	}
	if reasoning, ok := usageTokenCount(value["reasoning_tokens"]); ok {
		return reasoning
	}
	return 0
}

// usageInt 按候选键顺序取第一个合法的非负整数 Token 字段。
func usageInt(values map[string]any, keys ...string) (int64, bool) {
	for _, key := range keys {
		if value, ok := usageTokenCount(values[key]); ok {
			return value, true
		}
	}
	return 0, false
}

// usageTokenCount 只接受非负整数：负数、布尔、浮点、字符串与缺失值都视为无效。
func usageTokenCount(raw any) (int64, bool) {
	number, ok := raw.(json.Number)
	if !ok {
		return 0, false
	}
	value, err := number.Int64()
	if err != nil || value < 0 {
		return 0, false
	}
	return value, true
}

// ProviderUsageResult 把归一化后的供应商计量转换为落库结果。
func ProviderUsageResult(values UsageCounts) UsageResult {
	return UsageResult{
		InputTokens:     values.InputTokens,
		OutputTokens:    values.OutputTokens,
		TotalTokens:     values.TotalTokens,
		CachedTokens:    values.CachedTokens,
		ReasoningTokens: values.ReasoningTokens,
		UsageSource:     database.UsageSourceProvider,
	}
}

// EstimatedUsageFields 构造估算 Usage 响应体与落库结果，缓存 Token 固定为 0。
func EstimatedUsageFields(input, output int64, method string) (map[string]any, UsageResult) {
	usage := map[string]any{
		"prompt_tokens":         input,
		"completion_tokens":     output,
		"total_tokens":          input + output,
		"prompt_tokens_details": map[string]any{"cached_tokens": int64(0)},
		"reasoning_tokens":      int64(0),
		"usage_source":          database.UsageSourceEstimated,
		"estimation_method":     method,
	}
	return usage, UsageResult{
		InputTokens:     input,
		OutputTokens:    output,
		TotalTokens:     input + output,
		CachedTokens:    0,
		ReasoningTokens: 0,
		UsageSource:     database.UsageSourceEstimated,
	}
}
