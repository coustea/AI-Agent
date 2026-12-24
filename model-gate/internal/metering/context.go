// context.go 负责模型上下文预算计算、公开上下文事实及响应头编码。
// 本文件不做 Token 内容估算、不接触 Usage 持久化或计量响应生命周期；
// WithContextFacts 供 ModelService.Chat 统一包装直通、重放与计量响应写出器。
package metering

import (
	"encoding/json"
	"fmt"
	"net/http"
)

const contextHeader = "X-ModelGate-Context"

// ContextBudget 描述选定模型的上下文窗口预算。
// contextWindow 来自模型目录；inputLimit 是构造时结合全局 safetyRatio 与
// maxOutputTokens 计算出的输入上限，构造后不再保留那两个原始因子。
type ContextBudget struct {
	contextWindow int
	inputLimit    int
}

// NewContextBudget 计算 input_budget = int(context_window*(1-safety_ratio)) - max_output_tokens；
// contextWindow 与 maxOutputTokens 来自模型目录，safetyRatio 来自全局 Token 配置。
// 结果非正表示模型限制或安全比例无法容纳输入，返回错误并由请求预检阶段失败关闭。
func NewContextBudget(contextWindow, maxOutputTokens int, safetyRatio float64) (ContextBudget, error) {
	// 先按安全比例收缩窗口并预留最大输出，再按整数截断，保证预算不会因取整被放大。
	inputLimit := int(float64(contextWindow)*(1-safetyRatio)) - maxOutputTokens
	if inputLimit <= 0 {
		// 非正预算无法安全接纳任何输入，必须拒绝而不是构造无效 ContextBudget。
		return ContextBudget{}, fmt.Errorf("input_budget must be greater than zero")
	}
	return ContextBudget{contextWindow: contextWindow, inputLimit: inputLimit}, nil
}

// InputLimit 返回已扣除安全余量与最大输出的可用输入上限。
func (b ContextBudget) InputLimit() int {
	return b.inputLimit
}

// Exceeds 判断已估算输入 Token 是否超过当前模型的输入预算。
func (b ContextBudget) Exceeds(inputTokens int) bool {
	// 边界采用严格大于：恰好等于输入预算仍视为允许，超过才拒绝。
	return inputTokens > b.inputLimit
}

// FactsWithBreakdown 生成同时携带语义分桶构成的上下文事实。
func (b ContextBudget) FactsWithBreakdown(inputTokens int, breakdown ContextBreakdown) ContextFacts {
	copyBreakdown := breakdown
	return ContextFacts{
		InputTokens:   inputTokens,
		InputBudget:   b.inputLimit,
		ContextWindow: b.contextWindow,
		Breakdown:     &copyBreakdown,
	}
}

// ContextFacts 是网关返回给客户端的上下文位置事实；字段名属于外部协议。
type ContextFacts struct {
	InputTokens   int               `json:"input_tokens"`
	InputBudget   int               `json:"input_budget"`
	ContextWindow int               `json:"context_window"`
	Breakdown     *ContextBreakdown `json:"breakdown,omitempty"`
}

// WriteHeader 把有效的上下文事实写入响应头；未启用预算时不写。
func (f ContextFacts) WriteHeader(header http.Header) {
	if f.InputBudget <= 0 || f.ContextWindow <= 0 {
		// 未启用预算或窗口非法时不写头，避免客户端收到零值或伪造的事实。
		return
	}
	encoded, err := json.Marshal(f)
	if err != nil {
		// 纯整数结构实际不会编码失败；防御性忽略，编码异常不能破坏正常响应写出。
		return
	}
	// 使用 Set 覆盖同名头，保证一个响应只携带一份最新的事实 JSON。
	header.Set(contextHeader, string(encoded))
}

// WithContextFacts 包装聊天响应写出器，使最终 2xx 响应暴露上下文事实；
// 1xx 原样透传，非成功状态不写该头；流式刷新通过 Flush 透传，
// Unwrap 供 http.ResponseController 访问底层写出器。
func WithContextFacts(writer http.ResponseWriter, facts ContextFacts) http.ResponseWriter {
	if facts.InputBudget <= 0 || facts.ContextWindow <= 0 {
		// 无效事实无需包装，原样返回可避免增加无意义的 Flusher/Unwrap 转发层。
		return writer
	}
	return &contextFactsWriter{ResponseWriter: writer, facts: facts}
}

// contextFactsWriter 只在最终 2xx 状态确认时写入上下文头，并保留 1xx 与流式刷新语义。
type contextFactsWriter struct {
	http.ResponseWriter
	facts       ContextFacts
	wroteHeader bool
}

// WriteHeader 记录最终状态；信息响应不是最终结果，不触发上下文头写入或冻结状态。
func (w *contextFactsWriter) WriteHeader(status int) {
	if status >= 100 && status < 200 {
		// 1xx 可多次出现且不是最终状态，必须即时透传，也不能让 wroteHeader 置位。
		w.ResponseWriter.WriteHeader(status)
		return
	}
	if w.wroteHeader {
		// 最终状态只生效一次，重复调用不得再次追加或改写上下文头。
		return
	}
	// 先置位再写头，确保后续 Write 或重复 WriteHeader 不会重复进入写头路径。
	w.wroteHeader = true
	if status >= 200 && status < 300 {
		// 只在最终 2xx 暴露上下文事实；错误状态不附带该头。
		w.facts.WriteHeader(w.ResponseWriter.Header())
	}
	w.ResponseWriter.WriteHeader(status)
}

// Write 在隐式 200 时先走状态处理，保证上下文头与响应头一起写出。
func (w *contextFactsWriter) Write(body []byte) (int, error) {
	if !w.wroteHeader {
		// 底层首次 Write 隐式 200；先调用 WriteHeader 才能在正文前带出上下文头。
		w.WriteHeader(http.StatusOK)
	}
	// 正文原样透传，不缓冲，保持流式与普通响应的即时写出语义。
	return w.ResponseWriter.Write(body)
}

// Flush 透传到底层 Flusher，维持 ReverseProxy 的 SSE 即时刷新行为。
func (w *contextFactsWriter) Flush() {
	// 只在底层支持 Flusher 时转发；包装器本身实现 Flush 供 ReverseProxy 识别 SSE。
	if flusher, ok := w.ResponseWriter.(http.Flusher); ok {
		flusher.Flush()
	}
}

// Unwrap 让 http.ResponseController 获取底层写出器。
func (w *contextFactsWriter) Unwrap() http.ResponseWriter { return w.ResponseWriter }
