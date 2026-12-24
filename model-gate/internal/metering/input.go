// input.go 负责规范化聊天输入的结构校验和输入 Token 估算。
// Input 由 service 从统一 ChatRequest 直接取出，与发往上游的上下文片段一致；
// parseInput 只校验数量与对象结构，measureInput 只累计 Token，未知消息扩展保守计数。
package metering

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
)

const (
	maxInputMessages     = 4096
	maxInputTools        = 128
	maxInputMessageBytes = 8 << 20
)

// Input 是估算器消费的规范化输入片段：只有 messages、tools 与伴随 tools 的
// tool_choice 属于模型上下文，其余生成控制字段不参与输入预算。
type Input struct {
	Messages   []json.RawMessage
	Tools      []json.RawMessage
	ToolChoice json.RawMessage
}

// ContextBreakdown 按语义分桶统计单次请求的输入 Token 构成。
type ContextBreakdown struct {
	System      int `json:"system"`
	Tools       int `json:"tools"`
	Summary     int `json:"summary"`
	User        int `json:"user"`
	Assistant   int `json:"assistant"`
	ToolResults int `json:"tool_results"`
}

// add 按分桶键累加单条消息的 Token 数，未知角色保守归入 User，保证总和等于 input_tokens。
func (b *ContextBreakdown) add(bucket string, tokens int) {
	switch bucket {
	case "system":
		b.System += tokens
	case "summary":
		b.Summary += tokens
	case "assistant":
		b.Assistant += tokens
	case "tool_results":
		b.ToolResults += tokens
	default:
		b.User += tokens
	}
}

// EstimateInputBreakdown 校验输入契约后同时返回输入 Token 总数与按语义分桶的构成明细。
func EstimateInputBreakdown(input Input) (int, ContextBreakdown, error) {
	// 先完成结构契约校验，保证进入计数阶段的消息与工具形状可信。
	parsed, err := parseInput(input)
	if err != nil {
		return 0, ContextBreakdown{}, err
	}
	// measureInput 遇到任何非法内容都会返回 0 与错误，不暴露部分累计值。
	return measureInput(parsed)
}

// parsedInput 保存通过顶层契约校验的输入片段，供纯计数阶段使用。
type parsedInput struct {
	messages   []json.RawMessage
	tools      []json.RawMessage
	toolChoice json.RawMessage
}

// parseInput 校验消息存在性、数量与工具条目对象形状；不计算 Token，也不解析消息内部内容。
// 仅 nil messages 视为缺失并拒绝，显式空数组可通过本函数。
func parseInput(input Input) (parsedInput, error) {
	if input.Messages == nil {
		// nil 代表 messages 字段缺失；显式空切片表示已提供数组，不在这里拒绝。
		return parsedInput{}, fmt.Errorf("%w: messages is required", ErrInvalidRequest)
	}
	if len(input.Messages) > maxInputMessages {
		// 顶层数量上限是资源边界，防止超长数组放大后续逐条解析与估算成本。
		return parsedInput{}, fmt.Errorf("%w: too many messages (max %d)", ErrInvalidRequest, maxInputMessages)
	}
	if len(input.Tools) > maxInputTools {
		// 工具数量同样有界，避免大量工具定义消耗预算计算与上游序列化资源。
		return parsedInput{}, fmt.Errorf("%w: too many tools (max %d)", ErrInvalidRequest, maxInputTools)
	}
	if err := validateObjectEntries(input.Tools, "tools"); err != nil {
		// 工具元素必须是 JSON 对象；在计数前统一拒绝 null/标量，避免形状分叉。
		return parsedInput{}, err
	}
	// 只拷贝切片头与原始 JSON 引用，不复制底层字节，供纯计数阶段只读访问。
	return parsedInput{
		messages:   input.Messages,
		tools:      input.Tools,
		toolChoice: input.ToolChoice,
	}, nil
}

// measureInput 对已通过顶层校验的输入累计 Token 与分桶构成；消息内容错误在此按原始顺序返回。
func measureInput(input parsedInput) (int, ContextBreakdown, error) {
	total := 0
	var breakdown ContextBreakdown
	// 消息按原始顺序累计；首条非法消息立即失败，错误定位对应调用方输入顺序。
	for _, raw := range input.messages {
		if len(raw) > maxInputMessageBytes {
			// 单条消息字节上限防止少量超大消息绕过数量限制耗尽内存与 CPU。
			return 0, ContextBreakdown{}, fmt.Errorf("%w: message exceeds %d bytes", ErrInvalidRequest, maxInputMessageBytes)
		}
		count, bucket, err := countMessage(raw)
		if err != nil {
			// 保留 countMessage 返回的契约错误分类，不再二次包装。
			return 0, ContextBreakdown{}, err
		}
		total += count
		breakdown.add(bucket, count)
	}

	// tools 是对象数组，校验后按紧凑 JSON 计数一次；
	// 发往上游的就是同一份 JSON，不重复计算结构。
	nonMessageTokens := 0
	// 闭包复用紧凑计数并汇入共享累计器；错误只用调用方给出的字段标签，避免泄露原始内容。
	addCompactTokens := func(raw json.RawMessage, label string) error {
		tokens, err := countCompactJSON(raw)
		if err != nil {
			// 仅保留标签不拼接原始载荷，防止错误日志或响应带出请求正文。
			return fmt.Errorf("%w: invalid %s", ErrInvalidRequest, label)
		}
		nonMessageTokens += tokens
		return nil
	}
	for _, raw := range input.tools {
		// 每个工具定义作为独立紧凑 JSON 累计，不共享结构开销。
		if err := addCompactTokens(raw, "tool definition"); err != nil {
			return 0, ContextBreakdown{}, err
		}
	}
	// tool_choice 只有与 tools 同时存在才会写入上游请求，单独传入时不占用上下文。
	if len(input.tools) > 0 && len(bytes.TrimSpace(input.toolChoice)) > 0 && !isJSONNull(input.toolChoice) {
		// 空白、缺失或 null 不是有效 tool_choice；有效值按紧凑 JSON 计入预算。
		if err := addCompactTokens(input.toolChoice, "tool_choice"); err != nil {
			return 0, ContextBreakdown{}, err
		}
	}
	breakdown.Tools = nonMessageTokens
	// 消息文本计数与工具/工具选择的结构 JSON 计数合并为总输入估算。
	return total + nonMessageTokens, breakdown, nil
}

// isJSONObject 利用外层 JSON 解码已保证元素语法合法的事实，仅按首字节判断对象形状，
// 避免为校验对象类型再分配一次临时 map。
func isJSONObject(raw json.RawMessage) bool {
	// 先去掉前导空白再检查首字节，否则带缩进的对象会被误判。
	trimmed := bytes.TrimSpace(raw)
	// 外层解码已保证 JSON 语法合法，首字节为 '{' 即可判定对象形状，无需再分配 map。
	return len(trimmed) > 0 && trimmed[0] == '{'
}

// validateObjectEntries 校验数组元素都是 JSON 对象；错误保留统一契约分类与字段名。
func validateObjectEntries(values []json.RawMessage, name string) error {
	for _, value := range values {
		if !isJSONObject(value) {
			// 只要存在非对象元素就整体拒绝，不做跳过或部分容错；错误带字段名便于定位。
			return fmt.Errorf("%w: %s entries must be objects", ErrInvalidRequest, name)
		}
	}
	return nil
}

// unmarshalObjectArray 解码 tool_calls 原始数组并确认每个元素都是对象。
func unmarshalObjectArray(raw json.RawMessage, name string) ([]json.RawMessage, error) {
	var values []json.RawMessage
	// RawMessage 保留每个元素原始字节；null 会得到 nil 且不报错，因此须单独检查 values 为 nil。
	if err := json.Unmarshal(raw, &values); err != nil || values == nil {
		return nil, fmt.Errorf("%w: %s must be an array", ErrInvalidRequest, name)
	}
	// 解码只保证数组语法，元素仍可能是标量或 null，必须逐项确认是对象。
	if err := validateObjectEntries(values, name); err != nil {
		return nil, err
	}
	return values, nil
}

// countCompactJSON 校验单个原始 JSON 值，并按紧凑编码计数。
func countCompactJSON(raw json.RawMessage) (int, error) {
	// 压缩失败说明原始值并非完整合法 JSON，错误交给上层包装为请求契约错误。
	compacted, err := compactJSON(raw)
	if err != nil {
		return 0, err
	}
	// 按无空白紧凑文本估算，结构空白不作为上下文内容占预算。
	return countText(compacted), nil
}

// countMessage 统计单条消息并返回对应分桶键；未知扩展字段按紧凑 JSON 保守计数。
func countMessage(raw json.RawMessage) (int, string, error) {
	var message map[string]json.RawMessage
	// 必须解码为对象：null 会得到 nil map 且无错误，数组/标量会让 Unmarshal 失败。
	if err := json.Unmarshal(raw, &message); err != nil || message == nil {
		return 0, "", fmt.Errorf("%w: invalid message", ErrInvalidRequest)
	}
	role, ok := jsonStringValue(message["role"])
	if !ok || strings.TrimSpace(role) == "" {
		// role 必填且必须是非空白字符串；缺失、null、数字或纯空白都拒绝。
		return 0, "", fmt.Errorf("%w: message role is required", ErrInvalidRequest)
	}
	isSummary := false
	if rawCategory, ok := message["category"]; ok && !isJSONNull(rawCategory) {
		// category 为可选扩展；出现且非 null 时只接受 "summary"，其它值拒绝以免未知分类绕过估算。
		var category string
		if err := json.Unmarshal(rawCategory, &category); err != nil || category != "summary" {
			return 0, "", fmt.Errorf("%w: invalid message category", ErrInvalidRequest)
		}
		isSummary = true
	}
	// 每条消息先计固定结构开销，再累加 role/name、内容与扩展字段的估算值。
	total := messageOverheadTokens
	role = strings.TrimSpace(role)
	bucket := "user"
	if isSummary {
		bucket = "summary"
	} else {
		switch role {
		case "system", "developer":
			bucket = "system"
		case "assistant":
			bucket = "assistant"
		case "tool", "function":
			bucket = "tool_results"
		}
	}
	name := ""
	if value, ok := jsonStringValue(message["name"]); ok {
		name = value
	} else if _, present := message["name"]; present {
		// name 缺失或 null 得到空串并视为无名字；存在且为其它非字符串类型时拒绝。
		return 0, "", fmt.Errorf("%w: message name must be a string", ErrInvalidRequest)
	}
	// 使用稳定前缀 "role name"，name 缺失时仍计 role 后的分隔空格。
	total += countText(role + " " + name)

	contentTokens, err := countContent(message["content"])
	if err != nil {
		// content 结构错误直接返回，前面累计值作废。
		return 0, "", err
	}
	total += contentTokens

	if rawCalls, ok := message["tool_calls"]; ok && !isJSONNull(rawCalls) {
		// tool_calls 非 null 时必须为对象数组；先验证元素形状再按紧凑 JSON 整体计数。
		if _, err := unmarshalObjectArray(rawCalls, "tool_calls"); err != nil {
			return 0, "", err
		}
		tokens, err := countCompactJSON(rawCalls)
		if err != nil {
			// 已通过 JSON 反序列化的值理论上不会压缩失败；仍防御性包装为契约错误。
			return 0, "", fmt.Errorf("%w: invalid tool_calls", ErrInvalidRequest)
		}
		total += tokens
	}
	// 已处理字段跳过；已知字符串扩展按原文计数，未知字段整体按紧凑 JSON 保守计数。
	for key, value := range message {
		switch key {
		case "role", "name", "content", "category", "tool_calls":
			continue
		case "tool_call_id", "reasoning_content", "reasoning", "function_call", "refusal":
			if isJSONNull(value) {
				// null 表示扩展未携带内容，不计 Token。
				continue
			}
			if text, isString := jsonStringValue(value); isString {
				// 字符串扩展按纯文本计数，避免把 JSON 引号与转义序列也算作上下文。
				total += countText(text)
				continue
			}
			// 非字符串扩展仍按紧凑 JSON 保守计数并校验合法性，防止换类型绕过预算。
			tokens, err := countCompactJSON(value)
			if err != nil {
				return 0, "", fmt.Errorf("%w: invalid message field %s", ErrInvalidRequest, key)
			}
			total += tokens
		default:
			// 未知扩展字段无论类型都按紧凑 JSON 计入，防止调用方塞入大负载逃过输入预算。
			tokens, err := countCompactJSON(value)
			if err != nil {
				return 0, "", fmt.Errorf("%w: invalid message field %s", ErrInvalidRequest, key)
			}
			total += tokens
		}
	}
	return total, bucket, nil
}

// countContent 统计字符串内容、文本块与固定开销图片；
// 未知或不支持的媒体块直接拒绝，文本块非字符串 text 与额外字段按契约报错或保守计数。
func countContent(raw json.RawMessage) (int, error) {
	if len(bytes.TrimSpace(raw)) == 0 || isJSONNull(raw) {
		// content 缺失、空字节或 null 视为无内容；空字符串仍会进入下面字符串分支计 0。
		return 0, nil
	}
	decoder := json.NewDecoder(bytes.NewReader(raw))
	// UseNumber 保留数字字面量，避免解码为 float64 后改写额外字段再计数失真。
	decoder.UseNumber()
	var value any
	if err := decoder.Decode(&value); err != nil {
		return 0, fmt.Errorf("%w: invalid message content", ErrInvalidRequest)
	}
	switch content := value.(type) {
	case string:
		// 纯字符串内容直接按文本计数。
		return countText(content), nil
	case []any:
		total := 0
		// 同条消息内文本块先拼接再统一估算，减少逐块取整和分隔造成的偏差。
		var text strings.Builder
		for _, item := range content {
			switch block := item.(type) {
			case string:
				// 数组中的裸字符串块按文本累加，不额外计结构开销。
				text.WriteString(block)
			case map[string]any:
				kind, _ := block["type"].(string)
				// type 缺失或非字符串会得到空 kind，落入 default 被拒绝，不能被当作零成本块。
				switch kind {
				case "image", "image_url", "input_image":
					// 图片按固定 Token 估算，不读取实际像素或载荷。
					total += imageEstimateTokens
					for key, extra := range block {
						switch key {
						case "type", "image_url", "url", "image", "detail", "source":
							continue
						}
						// 已声明的图像字段已被固定估算覆盖并跳过；未知附加字段逐个保守补计。
						tokens, err := countBlockExtra(key, extra)
						if err != nil {
							return 0, err
						}
						total += tokens
					}
				case "text", "input_text", "output_text":
					value, ok := block["text"].(string)
					if !ok {
						// 文本块必须带字符串 text；缺失、null 或非字符串都拒绝，不能当空块处理。
						return 0, fmt.Errorf("%w: text content block requires string text", ErrInvalidRequest)
					}
					text.WriteString(value)
					for key, extra := range block {
						if key == "type" || key == "text" {
							continue
						}
						// 文本块自身的额外字段逐个保守计数，防止未知负载逃过输入预算。
						tokens, err := countBlockExtra(key, extra)
						if err != nil {
							return 0, err
						}
						total += tokens
					}
				default:
					// 包括音频/视频及未知块类型：网关没有可靠估算方法，
					// 明确拒绝，而不是丢弃或假装它们零成本。
					return 0, fmt.Errorf("%w: content block type %q", ErrUnsupportedMedia, kind)
				}
			default:
				// 数组元素既不是字符串也不是对象（数字、布尔、null、嵌套数组）都按无效块拒绝。
				return 0, fmt.Errorf("%w: unsupported content block", ErrInvalidRequest)
			}
		}
		// 固定/JSON 附加字段计数与合并文本计数相加；合并文本只做一次向上取整。
		return total + countText(text.String()), nil
	default:
		// content 仅接受字符串或块数组；null 已提前处理，其它类型一律拒绝。
		return 0, fmt.Errorf("%w: message content must be a string or array", ErrInvalidRequest)
	}
}

// countBlockExtra 将内容块中未声明的额外字段按紧凑 JSON 保守计入 Token，
// 避免调用方借助未知字段把大负载带过输入预算；错误不暴露原始内容。
func countBlockExtra(key string, value any) (int, error) {
	// 把字段重编码为单字段 JSON 对象再按文本估算，结构字符也作为保守开销计入。
	encoded, err := json.Marshal(map[string]any{key: value})
	if err != nil {
		// 解码后的 JSON 值理论上均可重新编码；失败仍分类为契约错误，错误只带字段名。
		return 0, fmt.Errorf("%w: invalid content block field %s", ErrInvalidRequest, key)
	}
	return countText(string(encoded)), nil
}

var (
	// ErrUnsupportedMedia 标识网关无法可靠估算的媒体/未知内容块类型，供上层用 errors.Is 分类。
	ErrUnsupportedMedia = errors.New("media input not supported")
	// ErrInvalidRequest 标识输入结构或值违反请求契约，供上层映射为客户端请求错误。
	ErrInvalidRequest = errors.New("invalid request")
)
