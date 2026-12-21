// output.go 从非流式 message 或 SSE 增量流估算输出 Token。
// 累加器只依赖纯计数函数，不依赖响应生命周期状态；流式工具调用分片按 index 合并，
// 只对最终规范 JSON 计费一次，累计内容有大小上限。
// 属于 metering 包的纯输出估算逻辑：由 sse.go 的流观察器与非流式结算调用，
// 不访问调用租约、Usage 持久化或 HTTP 写出状态。
package metering

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"sort"
	"strings"
)

const (
	// 单次响应累计的 content/reasoning/tool_call 文本与元数据共享字节预算上限（8 MiB）。
	maxOutputBytes = 8 << 20
	// 单个响应允许创建的 choice 数量上限，超过后拒绝继续累计并标记估算不可靠。
	maxOutputChoices = 128
	// 单个 choice 允许合并的 tool_call index 数量上限，防止大量零长度分片耗尽内存。
	maxOutputToolCalls = 1024
)

// errOutputEstimateUnavailable 表示输出累计触及字节或数量预算上限，估算结果不可信；
// JSON 结构错误由 addChoices/addToolCalls 直接返回各自的解析错误。
var errOutputEstimateUnavailable = errors.New("output cannot be reliably estimated")

// EstimateOutputTokens 估算单个 choice/message 的输出 Token。
// 固定计入 assistant 消息结构开销，再分别累加 content、非空 reasoning 与已规范化的
// toolCalls JSON 文本；任一字段为空时对应内容计为 0。toolCalls 应由调用方先合并为
// 规范数组 JSON，避免重复分片被重复计费。返回启发式 Token 数，不做精确分词。
func EstimateOutputTokens(content, reasoning, toolCalls string) int {
	// 固定计入 assistant 角色与消息结构开销；即使输出为空，每个 choice 仍有基础 Token 成本。
	total := messageOverheadTokens + countText("assistant")
	// content 按启发式规则计入；空字符串由 countText 返回 0。
	total += countText(content)
	// 推理文本单独累加而非从 content 推算；空串跳过以免无意义计数调用。
	if reasoning != "" {
		total += countText(reasoning)
	}
	// 工具调用只累计规范化 JSON 字符串，调用方负责消除流式分片结构重复。
	if toolCalls != "" {
		total += countText(toolCalls)
	}
	return total
}

// estimateCompletionOutput 汇总非流式消息每个 choice 的输出 Token，复用与 SSE 相同的
// 有界累加器。rawChoices 为顶层 choices 的原始 JSON；空或 null 返回 (0, nil)。
// 结构非法或 choice/工具调用/字节数超过预算时返回错误，由调用方将本次估算判为不可靠；
// 非流式模式只读取各 choice 的 message 对象，不读取 delta 或 usage。
func estimateCompletionOutput(rawChoices json.RawMessage) (int, error) {
	// 空或 null 的 choices 表示没有可估算内容，直接返回 0 而不创建累加器。
	if len(bytes.TrimSpace(rawChoices)) == 0 || isJSONNull(rawChoices) {
		return 0, nil
	}
	// 每次估算使用独立累加器，预算与已合并工具调用状态不会跨响应共享。
	acc := newOutputAccumulator()
	// streaming=false 表示选择 message 字段解析非流式完整内容。
	if err := acc.addChoices(rawChoices, false); err != nil {
		return 0, err
	}
	// estimate 会再次检查预算溢出标记；超限返回错误而不是对截断内容部分计费。
	return acc.estimate()
}

// extractTextFromContent 从字符串或块数组 content 中提取文本；缺失、null 或非法 JSON
// 返回空串。非文本块没有可靠的输出 Token 口径，只拼接字符串块与带字符串 text 的块，
// 其余类型按文本提取规则忽略。
func extractTextFromContent(raw json.RawMessage) string {
	// 缺失或 null 的 content 按空文本处理；调用方据此只损失文本估算，不视为整体协议错误。
	if len(bytes.TrimSpace(raw)) == 0 || isJSONNull(raw) {
		return ""
	}
	decoder := json.NewDecoder(bytes.NewReader(raw))
	// 通用解码只提取文本字段；UseNumber 让无关数字值保留为 json.Number，避免大数按 float64 解码溢出导致整个 content 解码失败并回退为空文本。
	decoder.UseNumber()
	var value any
	// 非法 JSON 内容回退为空文本，输出估算不因局部 content 结构损坏而中断整个响应。
	if err := decoder.Decode(&value); err != nil {
		return ""
	}
	switch content := value.(type) {
	case string:
		// 纯字符串 content 是最常见形态，直接作为整段文本返回。
		return content
	case []any:
		// 块数组保持原始顺序拼接，不插入分隔符，维持与原文一致的估算口径。
		var builder strings.Builder
		for _, item := range content {
			switch block := item.(type) {
			case string:
				builder.WriteString(block)
			case map[string]any:
				// 仅检查字符串型 text 字段而不依赖 type，兼容不同供应商的文本块类型命名；非文本块通常没有字符串 text。
				if text, ok := block["text"].(string); ok {
					builder.WriteString(text)
				}
			}
		}
		return builder.String()
	default:
		// 数字、布尔、对象等其它形态没有可提取的文本内容，按空文本处理。
		return ""
	}
}

// reasoningFromFields 只取一个推理通道；供应商常同时发送镜像的 reasoning_content
// 与 reasoning，相加会重复计费。
// fields 为 delta/message 的原始字段表；优先返回非空 reasoning_content，缺失、非法或空文本时
// 才回退 reasoning，仅做文本提取，不修改 fields，也不根据普通 content 推断推理用量。
func reasoningFromFields(fields map[string]json.RawMessage) string {
	// 优先取 reasoning_content；一旦提取到非空文本立即返回，屏蔽可能镜像的 reasoning 防止重复计费。
	if value := extractTextFromContent(fields["reasoning_content"]); value != "" {
		return value
	}
	// 仅当 reasoning_content 缺失、非法或为空时才回退 reasoning，两通道绝不累加。
	return extractTextFromContent(fields["reasoning"])
}

// outputAccumulator 有界累计输出，并按 index 合并流式工具调用分片。
// 只对最终规范的 tool_call JSON 计费一次。
type outputAccumulator struct {
	choices  map[int]*choiceOutput
	order    []int
	used     int
	limit    int
	overflow bool
}

// choiceOutput 保存单个 choice 的累计文本与按 index 索引的工具调用。
type choiceOutput struct {
	content   strings.Builder
	reasoning strings.Builder
	tools     map[int]*toolCallOutput
	toolOrder []int
}

// toolCallOutput 保存跨流式分片合并后的规范字段。
type toolCallOutput struct {
	id        string
	kind      string
	name      string
	arguments strings.Builder
}

// newOutputAccumulator 为一次响应创建有界累加器，初始化 choice 映射并把全局字节预算设为 maxOutputBytes。
// 返回的累加器非并发安全，只由单次响应的累计路径独占使用，不跨响应复用。
func newOutputAccumulator() *outputAccumulator {
	// 每次创建都获得独立的 choices、已用字节计数与溢出标记；limit 固定为本包常量 maxOutputBytes。
	return &outputAccumulator{choices: make(map[int]*choiceOutput), limit: maxOutputBytes}
}

// choice 返回按 index 对应的 choice 累加器，首次出现时按顺序登记到 order。
// 本方法不校验 maxOutputChoices 上限，需由调用方在首次创建前检查；非并发安全。
func (a *outputAccumulator) choice(index int) *choiceOutput {
	// 同一 index 可能跨多个流式事件重复出现，命中已有项时必须复用同一累加器以避免重复计费。
	c, ok := a.choices[index]
	if !ok {
		// 首次见到该 choice 时创建独立内容/推理缓冲与工具调用映射。
		c = &choiceOutput{tools: make(map[int]*toolCallOutput)}
		a.choices[index] = c
		// 每个新 index 只登记一次，供汇总阶段遍历；重复登记会导致同一 choice 被重复估算。
		a.order = append(a.order, index)
	}
	return c
}

// appendText 只在全局输出预算内追加文本；一旦超限，仅置 overflow 并停止累计，
// 不中止调用方的响应转发，但此后整体估算会判为不可靠。
func (a *outputAccumulator) appendText(dst *strings.Builder, text string) {
	// 空文本不消耗预算；overflow 是粘性标记，一旦超限就不再接受任何部分文本，避免基于截断内容估算。
	if text == "" || a.overflow {
		return
	}
	// 使用严格大于：恰好等于 limit 仍允许；任一附加片段超出剩余预算时整条估算立即作废，绝不静默截断。
	if a.used+len(text) > a.limit {
		a.overflow = true
		return
	}
	// 仅在预算内写入内容并同步累计 used，保证后续限额判断与实际累计字节数一致。
	dst.WriteString(text)
	a.used += len(text)
}

// appendValue 对只保留首个取值的工具调用元数据计费，避免大量不同的
// id/type/name 绕过文本预算。value 为空、目标字段已有值或已溢出时不写入；
// 首次成功写入的值占用全局字节预算，超限同样置 overflow。
func (a *outputAccumulator) appendValue(dst *string, value string) {
	// 空值不占预算；只保留首个非空值，后续重复或不同值都被忽略，防止伪造大量元数据绕过限额。
	if value == "" || *dst != "" || a.overflow {
		return
	}
	// 元数据与正文共享同一字节预算；超限时置粘性 overflow，使估算整体失败而不是漏计后续元数据。
	if a.used+len(value) > a.limit {
		a.overflow = true
		return
	}
	// 首次非空值写入规范字段并累计字节数，后续分片看到目标非空即直接跳过。
	*dst = value
	a.used += len(value)
}

// addChoices 消费 SSE choices 数组（流式）或 message choices 数组（非流式），
// 合并 content、reasoning 与工具调用增量。
// raw 为 choices 的原始 JSON；空或 null 视为无内容。streaming 为 true 时读取各 choice 的
// delta 对象，否则读取 message 对象；index 缺省时使用数组位置，显式 index 必须是合法非负整数。
// 结构或索引非法返回解析错误；choice 数量达到 maxOutputChoices 后置 overflow 并跳过新增项，
// 流式由 finishSSE、非流式由 estimate 判为估算不可靠。调用会修改累加器，非并发安全。
func (a *outputAccumulator) addChoices(raw json.RawMessage, streaming bool) error {
	// 空或 null 的 choices 没有可累计内容，直接成功返回；非空但类型错误的输入交给后面的数组解析报错。
	if len(bytes.TrimSpace(raw)) == 0 || isJSONNull(raw) {
		return nil
	}
	var choices []json.RawMessage
	// choices 必须是 JSON 数组；类型错误或语法错误直接返回，估算不能默默退化为零输出。
	if err := json.Unmarshal(raw, &choices); err != nil {
		return fmt.Errorf("choices must be an array")
	}
	// 按数组位置遍历；position 作为缺少 index 字段时的默认 choice 索引。
	for position, rawChoice := range choices {
		var choice map[string]json.RawMessage
		// 每个 choice 必须是 JSON 对象；null、标量或非法 JSON 都拒绝，避免用残缺结构估算。
		if err := json.Unmarshal(rawChoice, &choice); err != nil || choice == nil {
			return fmt.Errorf("choice must be an object")
		}
		index := position
		// 缺省或 null 的 index 退化为数组位置，兼容非流式或省略 index 的上游响应。
		if rawIndex, ok := choice["index"]; ok && !isJSONNull(rawIndex) {
			var parsed int
			// 显式 index 必须是非负整数；它用于跨 SSE 事件定位同一 choice，非法值会让合并错位。
			if err := json.Unmarshal(rawIndex, &parsed); err != nil || parsed < 0 {
				return fmt.Errorf("choice index must be a non-negative integer")
			}
			index = parsed
		}
		// 流式增量位于 delta，非流式完整输出位于 message；两种路径共用后续累计逻辑。
		field := "delta"
		if !streaming {
			field = "message"
		}
		rawFields, ok := choice[field]
		// 缺少正文对象或为 null（如仅含元数据/usage 的块）时跳过，不改变已有累计状态。
		if !ok || isJSONNull(rawFields) {
			continue
		}
		var parts map[string]json.RawMessage
		// delta/message 必须是对象；非对象或非法 JSON 返回错误，避免按错误结构静默漏计内容。
		if err := json.Unmarshal(rawFields, &parts); err != nil || parts == nil {
			return fmt.Errorf("choice %s must be an object", field)
		}
		c, exists := a.choices[index]
		// 同一 index 可能出现在多条流式事件中，复用已有 choice 累加器合并增量而不是重复创建。
		if !exists {
			// 结构数量也属于有界解析预算：拒绝继续创建 choice，标记不可靠估算。
			if len(a.choices) >= maxOutputChoices {
				a.overflow = true
				continue
			}
			c = a.choice(index)
		}
		// content 按文本提取规则累加；字符串与文本块中的文本会被计入，非文本块忽略。
		a.appendText(&c.content, extractTextFromContent(parts["content"]))
		// refusal 是 assistant 的可见拒绝内容，与非流式消息一样计入输出估算。
		a.appendText(&c.content, extractTextFromContent(parts["refusal"]))
		// 推理通道只择一提取后累加，镜像的 reasoning_content/reasoning 不会被相加。
		a.appendText(&c.reasoning, reasoningFromFields(parts))
		// tool_calls 存在且非 null 时按 index 合并增量；缺失或 null 表示本分片没有工具调用更新。
		if rawCalls, ok := parts["tool_calls"]; ok && !isJSONNull(rawCalls) {
			if err := a.addToolCalls(c, rawCalls); err != nil {
				return err
			}
		}
	}
	return nil
}

// addToolCalls 按 index 合并 tool_call 增量：流式分片常只重复 index/arguments，
// id/type/name 只保留一次，arguments 顺序拼接。
// out 为当前 choice 的累加器；raw 为 tool_calls 原始 JSON 数组。数组、元素、function 或
// index 结构非法时返回解析错误；单个 choice 的 index 数量达到 maxOutputToolCalls 后
// 置 overflow 并跳过新调用，流式由 finishSSE、非流式由 estimate 判为估算不可靠。本方法修改 out，非并发安全。
func (a *outputAccumulator) addToolCalls(out *choiceOutput, raw json.RawMessage) error {
	var calls []json.RawMessage
	// tool_calls 必须是 JSON 数组；非数组或语法错误直接返回，防止误把畸形调用当成无工具调用。
	if err := json.Unmarshal(raw, &calls); err != nil {
		return fmt.Errorf("tool_calls must be an array")
	}
	// 遍历数组位置；position 仅在缺少显式 index 时作为默认工具调用索引。
	for position, rawCall := range calls {
		var call map[string]json.RawMessage
		// 每个 tool_call 必须是对象；null、标量或非法 JSON 都拒绝，避免无法合并的字段被忽略。
		if err := json.Unmarshal(rawCall, &call); err != nil || call == nil {
			return fmt.Errorf("tool_calls entries must be objects")
		}
		index := position
		// 缺少或 null 的 index 退化为数组位置，兼容非流式响应或未携带 index 的上游格式。
		if rawIndex, ok := call["index"]; ok && !isJSONNull(rawIndex) {
			var parsed int
			// 显式 index 必须是非负整数；非法值会导致跨分片合并错位，直接返回错误。
			if err := json.Unmarshal(rawIndex, &parsed); err != nil || parsed < 0 {
				return fmt.Errorf("tool_calls index must be a non-negative integer")
			}
			index = parsed
		}
		merged, ok := out.tools[index]
		// 同一 index 的分片复用已有调用记录，只追加 arguments 并首次填充元数据，避免重复计费。
		if !ok {
			// 每个 choice 的工具调用数量有界，防止大量零长度分片撑大内存与估算开销。
			if len(out.tools) >= maxOutputToolCalls {
				a.overflow = true
				continue
			}
			// 首次见到的 index 创建独立规范字段容器并登记顺序，最终只输出一条工具调用记录。
			merged = &toolCallOutput{}
			out.tools[index] = merged
			out.toolOrder = append(out.toolOrder, index)
		}
		// id/type/name 只接受 JSON 字符串并只保留首个非空值；null、非字符串及后续重复值都被忽略。
		if id, ok := jsonStringValue(call["id"]); ok {
			a.appendValue(&merged.id, id)
		}
		if kind, ok := jsonStringValue(call["type"]); ok {
			a.appendValue(&merged.kind, kind)
		}
		// function 存在且非 null 时才解析名称与参数；缺失或 null 表示本分片不更新函数字段。
		if rawFunction, exists := call["function"]; exists && !isJSONNull(rawFunction) {
			var function map[string]json.RawMessage
			// function 必须是对象；非对象或非法 JSON 返回错误，避免丢弃损坏的函数调用参数。
			if err := json.Unmarshal(rawFunction, &function); err != nil || function == nil {
				return fmt.Errorf("tool_call function must be an object")
			}
			// name 通常只在首个分片出现，后续分片重复或变化值由 appendValue 忽略。
			if name, ok := jsonStringValue(function["name"]); ok {
				a.appendValue(&merged.name, name)
			}
			// arguments 增量通常为字符串片段，兼容服务也可能直接发送对象等非字符串 JSON；null 表示本片未提供参数，跳过。
			if rawArguments, exists := function["arguments"]; exists && !isJSONNull(rawArguments) {
				var arguments string
				if err := json.Unmarshal(rawArguments, &arguments); err != nil {
					// 少数兼容服务发送对象而非 JSON 字符串，按其紧凑 JSON 作为参数片段。
					arguments = compactJSONString(rawArguments)
				}
				// 参数片段按到达顺序拼接进同一缓冲，最终规范 JSON 只序列化并计费一次；拼接同样受全局字节预算约束。
				a.appendText(&merged.arguments, arguments)
			}
		}
	}
	return nil
}

// compactJSONString 返回已知合法 JSON 值的紧凑表示；调用方必须保证 raw 已由外层
// JSON 对象成功解码（例如非字符串的工具参数对象），因为本函数忽略 compactJSON 的语法错误，
// 非法输入会返回不可用结果而不报错。
func compactJSONString(raw json.RawMessage) string {
	// 外层对象解码已校验 JSON 语法，这里 compact 只做去空白；忽略错误仅作为不可达分支的兜底。
	compacted, _ := compactJSON(raw)
	return compacted
}

// canonicalToolCallsJSON 构造最终 tool_calls 数组，消除流式结构重复：index 与重复的
// id/type/name 不按分片逐条输出，arguments 只做一次 JSON 字符串转义。
// c 非 nil；结果按工具调用 index 升序排列，保证分片顺序不影响规范输出；每个调用输出
// 一条对象，空的 id/type 由 omitempty 省略。返回 "" 表示无工具调用；编码失败时返回
// json.Marshal 错误，不修改 c。
func (a *outputAccumulator) canonicalToolCallsJSON(c *choiceOutput) (string, error) {
	// 没有工具调用时不生成任何 JSON，避免空数组仍产生额外 Token 开销。
	if len(c.toolOrder) == 0 {
		return "", nil
	}
	// 复制再排序，避免修改累加器内部顺序；按 index 升序输出保证结果与 map 迭代和分片到达顺序无关。
	indices := append([]int(nil), c.toolOrder...)
	sort.Ints(indices)
	// 规范结构固定字段名与顺序，并省略空 id/type；arguments 作为完整字符串只编码一次。
	type canonicalFunction struct {
		Name      string `json:"name"`
		Arguments string `json:"arguments"`
	}
	type canonicalCall struct {
		ID       string            `json:"id,omitempty"`
		Type     string            `json:"type,omitempty"`
		Function canonicalFunction `json:"function"`
	}
	// 预分配容量并逐项转换，合并后的每个 index 只输出一条规范记录。
	calls := make([]canonicalCall, 0, len(indices))
	for _, index := range indices {
		merged := c.tools[index]
		calls = append(calls, canonicalCall{
			ID:   merged.id,
			Type: merged.kind,
			Function: canonicalFunction{
				Name:      merged.name,
				Arguments: merged.arguments.String(),
			},
		})
	}
	// 统一在最后进行一次 JSON 序列化，调用方按最终规范字符串估算一次 Token，避免分片重复计数。
	encoded, err := json.Marshal(calls)
	if err != nil {
		// 字符串结构编码失败时把错误交给上层，使本次估算失败而不是使用不完整工具调用。
		return "", err
	}
	return string(encoded), nil
}

// estimate 把累计内容换算为输出 Token；每个 choice 记一次消息开销。
// 若累计期间任一文本、元数据、choice 或工具调用触及预算，返回 errOutputEstimateUnavailable，
// 绝不为截断内容给出部分估算；规范工具调用编码失败时返回该编码错误。
// 遍历顺序按 choice index 排序，只读累加器，不修改内部状态。
func (a *outputAccumulator) estimate() (int, error) {
	// overflow 是粘性标志：任一结构或字节超限都拒绝整体估算，不能对截断后的文本部分计费。
	if a.overflow {
		return 0, errOutputEstimateUnavailable
	}
	// 复制索引并排序，保证汇总顺序确定且不修改累加器内部切片顺序；结果不依赖流式事件到达顺序。
	indices := append([]int(nil), a.order...)
	sort.Ints(indices)
	total := 0
	// 每个 choice 独立构造规范工具调用 JSON 并估算，多个 choice 的 Token 累加而不是只取首个。
	for _, index := range indices {
		c := a.choices[index]
		toolCalls, err := a.canonicalToolCallsJSON(c)
		if err != nil {
			// 规范编码失败必须向上返回错误，防止丢弃工具调用参数导致输出被低估。
			return 0, err
		}
		// 内容、推理与规范工具调用一起换算，并包含该 choice 的一次消息结构开销。
		tokens := EstimateOutputTokens(c.content.String(), c.reasoning.String(), toolCalls)
		total += tokens
	}
	return total, nil
}
