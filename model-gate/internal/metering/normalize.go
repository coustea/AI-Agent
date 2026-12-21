// normalize.go 负责把不同供应商的 Usage 字段归一化为统一结构、构造估算 Usage，
// 并为完整响应结算 Provider 优先的 Usage 事实与响应体 payload。
// 属于 metering 包的响应 Usage 归一化契约层：输出估算委托 output.go，不负责
// 输入 Token 估算（input.go）或调用状态持久化（call.go/usage.go）。
package metering

import (
	"bytes"
	"encoding/json"
	"math"

	"github.com/coustea/ModelGate/internal/model"
)

// NormalizeProviderUsage 将供应商 usage 归一化为统一结构。
// 缓存字段优先标准 prompt_tokens_details.cached_tokens（合法 0 不回退），
// 其次按固定顺序取第一个合法供应商字段，绝不相加，最终截断到 input_tokens。
// 必须同时具备合法的输入与输出计数，避免把残缺的供应商统计冒充完整 Usage。
// reasoning_tokens 只读取供应商明确给出的明细字段，并截断到 output_tokens。
// raw 必须能解码为 JSON 对象；非法 JSON、null、缺少合法输入或输出计数以及
// input+output 溢出都返回 false，且不返回部分结果。该函数不修改 raw。
// 返回值依次为写回响应的 usage 映射、持久化用 UsageResult 与是否成功。
func NormalizeProviderUsage(raw json.RawMessage) (map[string]any, UsageResult, bool) {
	decoder := json.NewDecoder(bytes.NewReader(raw))
	// UseNumber 保留原始数字字面量，避免 float64 转换把小数或大整数舍入改写后冒充合法 Token。
	decoder.UseNumber()
	var value map[string]any
	// 非对象、null 或语法错误的 JSON 不视为 Provider Usage，交给上层回退估算。
	if err := decoder.Decode(&value); err != nil || value == nil {
		return nil, UsageResult{}, false
	}
	// 输入计数标准键优先，兼容 input_tokens 别名；多个候选只取第一个合法非负整数。
	input, hasInput := usageInt(value, "prompt_tokens", "input_tokens")
	// 输出计数同样标准键优先、兼容 output_tokens；缺少任一侧计数都拒绝整条 Provider Usage。
	output, hasOutput := usageInt(value, "completion_tokens", "output_tokens")
	// 两个合法 int64 之和仍可能溢出；溢出值不能进入 Usage 持久化与查询聚合。
	if !hasInput || !hasOutput || input > math.MaxInt64-output {
		return nil, UsageResult{}, false
	}
	cached := normalizedCachedTokens(value)
	// cached_tokens 是 prompt_tokens 子集；上游超报时截断到输入总量，满足持久化校验不变量。
	if cached > input {
		cached = input
	}
	// 用归一化后的整数覆盖标准字段并重算 total，忽略上游自报的 total_tokens 防止与 input+output 不一致。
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
	// reasoning_tokens 是 completion_tokens 子集；超限时截断到输出总量以维持持久化不变量。
	if reasoning > output {
		reasoning = output
	}
	value["reasoning_tokens"] = reasoning
	// 保留 completion_tokens_details 的其它供应商明细，仅用归一化后的 reasoning_tokens 覆盖标准字段。
	completionDetails := map[string]any{}
	if existing, ok := value["completion_tokens_details"].(map[string]any); ok {
		for key, item := range existing {
			completionDetails[key] = item
		}
	}
	completionDetails["reasoning_tokens"] = reasoning
	value["completion_tokens_details"] = completionDetails
	// 显式标记来源为 provider，避免与估算 Usage 混淆。
	value["usage_source"] = model.UsageSourceProvider
	// 响应 payload 与持久化事实复用同一组归一化计数，保证客户端看到的 usage 与计费一致。
	return value, UsageResult{
		InputTokens: input, OutputTokens: output, TotalTokens: input + output,
		CachedTokens: cached, ReasoningTokens: reasoning,
		UsageSource: model.UsageSourceProvider,
	}, true
}

// normalizedCachedTokens 按固定优先级提取缓存 Token：
// 优先级依次为：1) prompt_tokens_details.cached_tokens；2) input_tokens_details.cached_tokens；
// 3) prompt_cache_hit_tokens（缓存命中）；4) cache_read_input_tokens（缓存读取）；5) cache_read（缓存读取）。
// 第一个合法值即为结果（包括 0），绝不累加多个字段，无效值仅被忽略。
func normalizedCachedTokens(value map[string]any) int64 {
	// 首先读取 OpenAI 标准 prompt_tokens_details.cached_tokens；合法值即使为 0 也立即返回。
	if details, ok := value["prompt_tokens_details"].(map[string]any); ok {
		if cached, ok := usageTokenCount(details["cached_tokens"]); ok {
			return cached
		}
	}
	// 标准 prompt 明细不合法时，才回退到 input_tokens_details.cached_tokens。
	if details, ok := value["input_tokens_details"].(map[string]any); ok {
		if cached, ok := usageTokenCount(details["cached_tokens"]); ok {
			return cached
		}
	}
	// 最后按固定顶层别名顺序匹配，首个合法字段胜出，绝不合并多个来源。
	for _, key := range []string{"prompt_cache_hit_tokens", "cache_read_input_tokens", "cache_read"} {
		if cached, ok := usageTokenCount(value[key]); ok {
			return cached
		}
	}
	// 全部候选都缺失或非法时返回 0，避免将畸形字段带入 Usage。
	return 0
}

// normalizedReasoningTokens 读取供应商明确提供的 reasoning 明细，绝不根据
// 推理文本推算。优先级：标准 completion_tokens_details、output_tokens_details、
// 顶层 reasoning_tokens；只取第一个合法非负整数。
func normalizedReasoningTokens(value map[string]any) int64 {
	// 先按标准顺序检查 completion_tokens_details 与 output_tokens_details，首个合法值即返回，不跨容器累加。
	for _, key := range []string{"completion_tokens_details", "output_tokens_details"} {
		if details, ok := value[key].(map[string]any); ok {
			if reasoning, ok := usageTokenCount(details["reasoning_tokens"]); ok {
				return reasoning
			}
		}
	}
	// 标准明细均无合法值时，才回退读取顶层 reasoning_tokens。
	if reasoning, ok := usageTokenCount(value["reasoning_tokens"]); ok {
		return reasoning
	}
	// 没有明确推理明细时固定为 0，绝不根据 content 文本推算推理用量。
	return 0
}

// usageInt 按候选键顺序取第一个合法的非负整数 Token 字段。
// 返回 (计数, true) 表示命中；非法或缺失字段被跳过，全部候选无效时返回 (0, false)。
// 多个候选值绝不相加，调用方据 ok 判断该字段是否足以构成完整 Usage。
func usageInt(values map[string]any, keys ...string) (int64, bool) {
	for _, key := range keys {
		// 候选键按优先级排列，首次命中合法非负整数即返回，后续别名不再读取。
		if value, ok := usageTokenCount(values[key]); ok {
			return value, true
		}
	}
	// 所有候选都缺失或非法；不能用 0 冒充合法字段，必须返回 false 让调用方拒绝残缺 Usage。
	return 0, false
}

// usageTokenCount 只接受非负整数：负数、布尔、浮点、字符串与缺失值都视为无效。
// 返回 (计数, true) 仅当 raw 是 UseNumber 解码出的非负 int64；否则返回 (0, false)。
func usageTokenCount(raw any) (int64, bool) {
	// 只接受 UseNumber 产生的 json.Number，拒绝 float64 等类型避免小数或大整数被浮点舍入后伪装成整数。
	number, ok := raw.(json.Number)
	if !ok {
		return 0, false
	}
	value, err := number.Int64()
	// Int64 通过基 10 ParseInt 解析，拒绝小数、指数写法（如 1e3）与超出 int64 范围的数字；负值也不是合法 Token 计数。
	if err != nil || value < 0 {
		return 0, false
	}
	return value, true
}

// CompletionUsage 是一次完整响应的 Usage 结算结果：Result 用于持久化，
// Payload 用于写回响应的 usage 字段；解析过程不修改输入 fields。
type CompletionUsage struct {
	Result  UsageResult
	Payload map[string]any
}

// ResolveCompletionUsage 按 Provider 优先、否则估算输出的规则决定本次响应的 Usage。
// 缺失或非法 Provider Usage 时不冒充真实统计，改为基于调用方输入估算与完整输出估算。
// fields 为完整响应顶层的原始 JSON 字段表，inputTokens 是调用方已估算的输入 Token，
// 仅在回退估算分支使用且调用方必须保证非负。
// 返回 error 仅发生在回退估算时 choices 解析失败或输出超出有界预算；此时调用方必须把调用记为 unknown。
func ResolveCompletionUsage(fields map[string]json.RawMessage, inputTokens int) (CompletionUsage, error) {
	// 仅当 usage 字段存在且非 null 时才尝试 Provider 解析；null 视为供应商未提供统计，交给估算。
	if raw, ok := fields["usage"]; ok && !isJSONNull(raw) {
		// 只有完整合法的 Provider 计数才采用；残缺、负数或溢出都视为无效并回退估算，绝不部分采信。
		if normalized, result, ok := NormalizeProviderUsage(raw); ok {
			return CompletionUsage{Result: result, Payload: normalized}, nil
		}
	}
	// Provider Usage 缺失或非法时只估算完整输出；输入沿用调用方已估算并用于预检的值，避免口径分叉。
	output, err := estimateCompletionOutput(fields["choices"])
	// choices 非法或输出结构超过预算时无法可靠估算，返回错误让响应层标记 unknown 而非按截断内容计费。
	if err != nil {
		return CompletionUsage{}, err
	}
	// 估算事实显式使用 estimated 来源，缓存与推理 Token 固定为 0，不冒充供应商明细。
	result := EstimatedUsage(int64(inputTokens), int64(output))
	// 同时返回持久化结果与响应 payload；payload 附带估算器名称与来源标识，使客户端能区分本地估算和供应商实测统计。
	return CompletionUsage{
		Result:  result,
		Payload: EstimatedUsagePayload(result, heuristicTokenizer),
	}, nil
}

// EstimatedUsage 构造估算 Usage 的计量事实，缓存与推理 Token 固定为 0。
// 调用方须保证 input 与 output 为非负、相加不溢出；本函数不做校验，来源固定为 estimated。
func EstimatedUsage(input, output int64) UsageResult {
	// total 恒由输入与输出相加推导，来源标为 estimated；未被观察到的缓存和推理计数保持 0。
	return UsageResult{
		InputTokens: input, OutputTokens: output, TotalTokens: input + output,
		CachedTokens: 0, ReasoningTokens: 0, UsageSource: model.UsageSourceEstimated,
	}
}

// EstimatedUsagePayload 把估算 Usage 事实渲染为响应体 usage 对象。
// method 是估算器名称（当前为 heuristic），仅写入响应提示字段，不改变持久化事实；
// 返回新的 map，不修改 result。
func EstimatedUsagePayload(result UsageResult, method string) map[string]any {
	// 额外暴露估算方法，便于客户端与排查人员识别估算口径；该字段只属于响应体，不落库。
	return map[string]any{
		"prompt_tokens":         result.InputTokens,
		"completion_tokens":     result.OutputTokens,
		"total_tokens":          result.TotalTokens,
		"prompt_tokens_details": map[string]any{"cached_tokens": result.CachedTokens},
		"reasoning_tokens":      result.ReasoningTokens,
		"usage_source":          result.UsageSource,
		"estimation_method":     method,
	}
}
