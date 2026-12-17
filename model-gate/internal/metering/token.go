// token.go implements input Token estimation, input_budget and output estimation
// for the single supported heuristic tokenizer. It consumes model capability
// specifications but never routes providers or persists Usage.
package metering

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"strings"
	"unicode/utf8"

	"github.com/coustea/ModelGate/internal/config"
)

const (
	messageOverheadTokens = 12
	imageEstimateTokens   = 1024

	// Request limits are shared by /v1/tokenize and the chat preflight so both
	// endpoints accept exactly the same request shapes and cannot bypass a limit
	// by calling the other endpoint.
	maxTokenizeMessages     = 4096
	maxTokenizeTools        = 128
	maxTokenizeMessageBytes = 8 << 20
)

// TokenEstimator applies one configured safety ratio to every model budget.
type TokenEstimator struct {
	safetyRatio float64
}

// NewTokenEstimator validates the safety ratio and creates an estimator.
func NewTokenEstimator(safetyRatio float64) (*TokenEstimator, error) {
	if !(safetyRatio > 0 && safetyRatio < 1) {
		return nil, fmt.Errorf("token safety ratio must be between 0 and 1")
	}
	return &TokenEstimator{safetyRatio: safetyRatio}, nil
}

// InputBudget calculates input_budget = int(context_window*(1-safety_ratio)) - max_output_tokens.
func (e *TokenEstimator) InputBudget(spec config.ModelSpec) (int, error) {
	budget := int(float64(spec.ContextWindow)*(1-e.safetyRatio)) - spec.MaxOutputTokens
	if budget <= 0 {
		return 0, fmt.Errorf("input_budget must be greater than zero")
	}
	return budget, nil
}

// ValidateModel 校验模型是否具备启动与对外可用所需的最基本能力：
// Tokenizer 已实现且输入预算为正。模型目录列表和进程启动共用这一判断，
// 避免把运行时必然失败的模型暴露给前端选择。
func (e *TokenEstimator) ValidateModel(spec config.ModelSpec) error {
	if _, err := estimatorName(spec.Tokenizer); err != nil {
		return fmt.Errorf("%w: %s", ErrUnsupportedTokenizer, spec.Tokenizer)
	}
	_, err := e.InputBudget(spec)
	return err
}

// EstimateInput is an explicit, documented approximation. It counts message
// roles, content, tool call payloads and every context-bearing top-level field;
// an unsupported structure is rejected instead of being silently ignored.
//
// The fixed six-bucket breakdown remains the public contract. Schema-like input
// (tools, tool_choice, response_format, legacy functions, unknown extensions) is
// conservatively placed in the tools bucket because there is no separate bucket.
func (e *TokenEstimator) Tokenize(spec config.ModelSpec, fields map[string]json.RawMessage) (TokenizeResult, error) {
	name, err := estimatorName(spec.Tokenizer)
	if err != nil {
		return TokenizeResult{}, fmt.Errorf("%w: %s", ErrUnsupportedTokenizer, spec.Tokenizer)
	}
	budget, err := e.InputBudget(spec)
	if err != nil {
		return TokenizeResult{}, err
	}

	messages, err := requiredMessageArray(fields)
	if err != nil {
		return TokenizeResult{}, err
	}
	if len(messages) > maxTokenizeMessages {
		return TokenizeResult{}, fmt.Errorf("%w: too many messages (max %d)", ErrInvalidRequest, maxTokenizeMessages)
	}
	tools, err := optionalObjectArray(fields["tools"], "tools")
	if err != nil {
		return TokenizeResult{}, err
	}
	functions, err := optionalObjectArray(fields["functions"], "functions")
	if err != nil {
		return TokenizeResult{}, err
	}
	if len(tools)+len(functions) > maxTokenizeTools {
		return TokenizeResult{}, fmt.Errorf("%w: too many tools (max %d)", ErrInvalidRequest, maxTokenizeTools)
	}

	// Capability validation happens before any budget math: an unsupported tool
	// or image is a hard 4xx error, never silently dropped or forwarded.
	hasToolChoice := hasNonNullField(fields, "tool_choice")
	hasFunctionCall := hasNonNullField(fields, "function_call")
	if (len(tools) > 0 || len(functions) > 0 || hasToolChoice || hasFunctionCall) && !spec.SupportsTools {
		return TokenizeResult{}, fmt.Errorf("%w", ErrUnsupportedTools)
	}
	if err := validateRoutingFields(fields); err != nil {
		return TokenizeResult{}, err
	}

	messageTokens := make([]int, 0, len(messages))
	total := 0
	images := 0
	mediaTokens := 0
	breakdown := TokenBreakdown{}
	for _, raw := range messages {
		if len(raw) > maxTokenizeMessageBytes {
			return TokenizeResult{}, fmt.Errorf("%w: message exceeds %d bytes", ErrInvalidRequest, maxTokenizeMessageBytes)
		}
		count, category, media, imageCount, err := countMessage(spec, raw)
		if err != nil {
			return TokenizeResult{}, err
		}
		messageTokens = append(messageTokens, count)
		breakdown.add(category, count)
		total += count
		mediaTokens += media
		images += imageCount
	}

	// Tools/functions are arrays of objects; validate them and count compact JSON
	// once. The same JSON is what is sent upstream, so no structure duplication.
	nonMessageTokens := 0
	for _, raw := range tools {
		tokens, err := countCompactJSON(raw)
		if err != nil {
			return TokenizeResult{}, fmt.Errorf("%w: invalid tool definition", ErrInvalidRequest)
		}
		nonMessageTokens += tokens
	}
	for _, raw := range functions {
		tokens, err := countCompactJSON(raw)
		if err != nil {
			return TokenizeResult{}, fmt.Errorf("%w: invalid function definition", ErrInvalidRequest)
		}
		nonMessageTokens += tokens
	}
	for _, key := range []string{"tool_choice", "response_format", "function_call"} {
		raw, ok := fields[key]
		if !ok || isJSONNull(raw) {
			continue
		}
		tokens, err := countCompactJSON(raw)
		if err != nil {
			return TokenizeResult{}, fmt.Errorf("%w: invalid %s", ErrInvalidRequest, key)
		}
		nonMessageTokens += tokens
	}

	// Any additional request field could carry context (for example a provider
	// extension containing a large schema). Count it conservatively instead of
	// pretending it does not consume the model's context window.
	for key, raw := range fields {
		if _, handled := handledTopLevelFields[key]; handled || isControlField(key) {
			continue
		}
		tokens, err := countCompactJSON(raw)
		if err != nil {
			return TokenizeResult{}, fmt.Errorf("%w: invalid field %s", ErrInvalidRequest, key)
		}
		nonMessageTokens += tokens
	}

	total += nonMessageTokens
	breakdown.Tools = nonMessageTokens
	method := name
	if mediaTokens > 0 {
		method += "+fixed_media"
	}
	return TokenizeResult{
		Model:            strings.TrimSpace(jsonString(fields["model"])),
		InputTokens:      total,
		ContextWindow:    spec.ContextWindow,
		MaxOutputTokens:  spec.MaxOutputTokens,
		InputBudget:      budget,
		Tokenizer:        name,
		Estimated:        true,
		EstimationMethod: method,
		MessageTokens:    messageTokens,
		ToolTokens:       nonMessageTokens,
		Media: MediaInfo{
			Images: images,
			Tokens: mediaTokens,
			Exact:  false,
		},
		Breakdown: breakdown,
	}, nil
}

// handledTopLevelFields are decoded explicitly by Tokenize or are not input.
var handledTopLevelFields = map[string]struct{}{
	"model": {}, "messages": {}, "tools": {}, "tool_choice": {}, "response_format": {},
	"functions": {}, "function_call": {},
}

// controlFields change generation behavior without being model input context.
// Unknown fields are NOT listed here: they are counted conservatively above.
var controlFields = map[string]struct{}{
	"stream": {}, "stream_options": {}, "max_tokens": {}, "max_completion_tokens": {},
	"temperature": {}, "top_p": {}, "n": {}, "stop": {}, "presence_penalty": {},
	"frequency_penalty": {}, "logit_bias": {}, "seed": {}, "user": {}, "parallel_tool_calls": {},
	"reasoning_effort": {}, "service_tier": {}, "store": {}, "metadata": {}, "modalities": {},
	"audio": {}, "thinking_budget": {}, "modelgate_thinking": {},
}

// isControlField reports whether key is a known non-context generation control.
func isControlField(key string) bool {
	_, ok := controlFields[key]
	return ok
}

// validateRoutingFields rejects caller attempts to override server-side routing
// or credentials. Provider selection is only from the trusted model catalog.
func validateRoutingFields(fields map[string]json.RawMessage) error {
	for _, key := range []string{"provider", "upstream_model", "base_url", "api_key", "api_key_id"} {
		if _, exists := fields[key]; exists {
			return fmt.Errorf("%w: field %q cannot override server routing", ErrInvalidRequest, key)
		}
	}
	return nil
}

// requiredMessageArray decodes messages and rejects missing/null/non-array forms.
func requiredMessageArray(fields map[string]json.RawMessage) ([]json.RawMessage, error) {
	raw, ok := fields["messages"]
	if !ok || isJSONNull(raw) {
		return nil, fmt.Errorf("%w: messages is required", ErrInvalidRequest)
	}
	var messages []json.RawMessage
	if err := json.Unmarshal(raw, &messages); err != nil || messages == nil {
		return nil, fmt.Errorf("%w: messages must be an array", ErrInvalidRequest)
	}
	return messages, nil
}

// optionalObjectArray decodes an optional array and verifies each element is a
// JSON object. Null is treated as absent for compatibility with JSON clients.
func optionalObjectArray(raw json.RawMessage, name string) ([]json.RawMessage, error) {
	if len(bytes.TrimSpace(raw)) == 0 || isJSONNull(raw) {
		return nil, nil
	}
	var values []json.RawMessage
	if err := json.Unmarshal(raw, &values); err != nil || values == nil {
		return nil, fmt.Errorf("%w: %s must be an array", ErrInvalidRequest, name)
	}
	for _, value := range values {
		var object map[string]json.RawMessage
		if err := json.Unmarshal(value, &object); err != nil || object == nil {
			return nil, fmt.Errorf("%w: %s entries must be objects", ErrInvalidRequest, name)
		}
	}
	return values, nil
}

// hasNonNullField reports whether one optional field exists with a non-null value.
func hasNonNullField(fields map[string]json.RawMessage, key string) bool {
	raw, ok := fields[key]
	if !ok {
		return false
	}
	return !isJSONNull(raw)
}

// isJSONNull reports whether raw is the JSON literal null.
func isJSONNull(raw json.RawMessage) bool {
	return string(bytes.TrimSpace(raw)) == "null"
}

// countCompactJSON validates one raw JSON value and counts its compact encoding.
func countCompactJSON(raw json.RawMessage) (int, error) {
	var compacted bytes.Buffer
	if err := json.Compact(&compacted, raw); err != nil {
		return 0, err
	}
	return countText(compacted.String()), nil
}

// EstimateOutput estimates completion Token cost for one choice/message.
func (e *TokenEstimator) EstimateOutput(spec config.ModelSpec, content, reasoning, toolCalls string) (int, error) {
	if _, err := estimatorName(spec.Tokenizer); err != nil {
		return 0, fmt.Errorf("%w: %s", ErrUnsupportedTokenizer, spec.Tokenizer)
	}
	total := messageOverheadTokens + countText("assistant")
	total += countText(content)
	if reasoning != "" {
		total += countText(reasoning)
	}
	if toolCalls != "" {
		total += countText(toolCalls)
	}
	return total, nil
}

// EstimationMethod returns the model's estimator name for an estimated Usage row.
func (e *TokenEstimator) EstimationMethod(spec config.ModelSpec) string {
	name, err := estimatorName(spec.Tokenizer)
	if err != nil {
		return ""
	}
	return name
}

// countMessage counts one message. Unknown extra fields are counted as compact
// JSON; their role-based bucket is determined solely by role/category.
func countMessage(spec config.ModelSpec, raw json.RawMessage) (int, string, int, int, error) {
	var message map[string]json.RawMessage
	if err := json.Unmarshal(raw, &message); err != nil || message == nil {
		return 0, "", 0, 0, fmt.Errorf("%w: invalid message", ErrInvalidRequest)
	}
	role, ok := jsonStringValue(message["role"])
	if !ok || strings.TrimSpace(role) == "" {
		return 0, "", 0, 0, fmt.Errorf("%w: message role is required", ErrInvalidRequest)
	}
	category, err := messageCategory(message, role)
	if err != nil {
		return 0, "", 0, 0, err
	}
	total := messageOverheadTokens
	role = strings.TrimSpace(role)
	name := ""
	if value, ok := jsonStringValue(message["name"]); ok {
		name = value
	} else if _, present := message["name"]; present {
		return 0, "", 0, 0, fmt.Errorf("%w: message name must be a string", ErrInvalidRequest)
	}
	total += countText(role + " " + name)

	contentTokens, mediaTokens, images, err := countContent(spec, message["content"])
	if err != nil {
		return 0, "", 0, 0, err
	}
	total += contentTokens

	if rawCalls, ok := message["tool_calls"]; ok && !isJSONNull(rawCalls) {
		var calls []json.RawMessage
		if err := json.Unmarshal(rawCalls, &calls); err != nil || calls == nil {
			return 0, "", 0, 0, fmt.Errorf("%w: tool_calls must be an array", ErrInvalidRequest)
		}
		for _, call := range calls {
			var object map[string]json.RawMessage
			if err := json.Unmarshal(call, &object); err != nil || object == nil {
				return 0, "", 0, 0, fmt.Errorf("%w: tool_calls entries must be objects", ErrInvalidRequest)
			}
		}
		tokens, err := countCompactJSON(rawCalls)
		if err != nil {
			return 0, "", 0, 0, fmt.Errorf("%w: invalid tool_calls", ErrInvalidRequest)
		}
		total += tokens
	}
	for _, key := range []string{"tool_call_id", "reasoning_content", "reasoning", "function_call", "refusal"} {
		if value, ok := message[key]; ok && !isJSONNull(value) {
			if text, isString := jsonStringValue(value); isString {
				total += countText(text)
			} else {
				tokens, err := countCompactJSON(value)
				if err != nil {
					return 0, "", 0, 0, fmt.Errorf("%w: invalid message field %s", ErrInvalidRequest, key)
				}
				total += tokens
			}
		}
	}
	// Any unrecognized message field is conservatively counted. The category
	// annotation is a gateway-only hint and does not consume model tokens.
	for key, value := range message {
		if _, handled := messageHandledFields[key]; handled {
			continue
		}
		tokens, err := countCompactJSON(value)
		if err != nil {
			return 0, "", 0, 0, fmt.Errorf("%w: invalid message field %s", ErrInvalidRequest, key)
		}
		total += tokens
	}
	return total, category, mediaTokens, images, nil
}

// messageHandledFields are accounted for by countMessage or are gateway-only.
var messageHandledFields = map[string]struct{}{
	"role": {}, "name": {}, "content": {}, "category": {}, "tool_calls": {},
	"tool_call_id": {}, "reasoning_content": {}, "reasoning": {},
	"function_call": {}, "refusal": {},
}

// messageCategory classifies a message into the fixed six public buckets.
func messageCategory(message map[string]json.RawMessage, role string) (string, error) {
	if raw, ok := message["category"]; ok && !isJSONNull(raw) {
		var category string
		if err := json.Unmarshal(raw, &category); err != nil || category != "summary" {
			return "", fmt.Errorf("%w: invalid message category", ErrInvalidRequest)
		}
		return "summary", nil
	}
	switch strings.TrimSpace(role) {
	case "system":
		return "system", nil
	case "assistant":
		return "assistant", nil
	case "tool":
		return "tool_results", nil
	default:
		return "user", nil
	}
}

// countContent counts string content, text blocks and fixed-cost images. Any
// unknown or unsupported media block is rejected instead of silently ignored.
func countContent(spec config.ModelSpec, raw json.RawMessage) (int, int, int, error) {
	if len(bytes.TrimSpace(raw)) == 0 || isJSONNull(raw) {
		return 0, 0, 0, nil
	}
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.UseNumber()
	var value any
	if err := decoder.Decode(&value); err != nil {
		return 0, 0, 0, fmt.Errorf("%w: invalid message content", ErrInvalidRequest)
	}
	switch content := value.(type) {
	case string:
		return countText(content), 0, 0, nil
	case []any:
		total := 0
		mediaTokens := 0
		images := 0
		var text strings.Builder
		for _, item := range content {
			switch block := item.(type) {
			case string:
				text.WriteString(block)
			case map[string]any:
				kind, _ := block["type"].(string)
				switch kind {
				case "image", "image_url", "input_image":
					if !spec.SupportsVision {
						return 0, 0, 0, fmt.Errorf("%w: image", ErrUnsupportedMedia)
					}
					images++
					mediaTokens += imageEstimateTokens
					total += imageEstimateTokens
				case "text", "input_text", "output_text":
					text.WriteString(stringValue(block["text"]))
				default:
					// This includes audio/video and unknown block types: the gateway
					// has no reliable estimator for them, so reject loudly rather
					// than dropping or pretending they cost nothing.
					return 0, 0, 0, fmt.Errorf("%w: content block type %q", ErrUnsupportedMedia, kind)
				}
			default:
				return 0, 0, 0, fmt.Errorf("%w: unsupported content block", ErrInvalidRequest)
			}
		}
		total += countText(text.String())
		return total, mediaTokens, images, nil
	default:
		return 0, 0, 0, fmt.Errorf("%w: message content must be a string or array", ErrInvalidRequest)
	}
}

// jsonString reads a JSON string field, returning "" for non-string values.
func jsonString(raw json.RawMessage) string {
	value, _ := jsonStringValue(raw)
	return value
}

// jsonStringValue reads a JSON string and reports whether the value was a string.
func jsonStringValue(raw json.RawMessage) (string, bool) {
	if len(bytes.TrimSpace(raw)) == 0 {
		return "", false
	}
	var value string
	if err := json.Unmarshal(raw, &value); err != nil {
		return "", false
	}
	return value, true
}

// stringValue extracts a string from an already-decoded arbitrary JSON value.
func stringValue(value any) string {
	text, _ := value.(string)
	return text
}

var (
	ErrUnsupportedTokenizer = errors.New("tokenizer not supported")
	ErrUnsupportedMedia     = errors.New("media input not supported")
	ErrUnsupportedTools     = errors.New("tools are not supported by this model")
	ErrInvalidRequest       = errors.New("invalid tokenize request")
)

// countText 按 ASCII 约 4 字符 1 Token、非 ASCII 约 1.5 Token 估算文本。
func countText(text string) int {
	if text == "" {
		return 0
	}
	total := utf8.RuneCountInString(text)
	nonASCII := 0
	for _, r := range text {
		if r > 127 {
			nonASCII++
		}
	}
	return int(math.Ceil(float64(total-nonASCII)/4 + float64(nonASCII)*1.5))
}

// MediaInfo 说明多模态输入的估算口径，不冒充供应商精确 Token 数。
type MediaInfo struct {
	Images int  `json:"images"`
	Tokens int  `json:"tokens"`
	Exact  bool `json:"exact"`
}

// TokenBreakdown 按消息角色、摘要与工具定义汇总输入 Token 构成，各项之和等于 input_tokens。
type TokenBreakdown struct {
	System      int `json:"system"`
	Tools       int `json:"tools"`
	Summary     int `json:"summary"`
	User        int `json:"user"`
	Assistant   int `json:"assistant"`
	ToolResults int `json:"tool_results"`
}

// add 将一条消息的 Token 计入其归类桶；归类键由 messageCategory 保证合法，未知键归入 user。
func (b *TokenBreakdown) add(category string, tokens int) {
	switch category {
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

// TokenizeResult 返回输入 Token 总估算、模型规格与逐条消息估算，供调用端拆分展示。
type TokenizeResult struct {
	Model            string         `json:"model"`
	InputTokens      int            `json:"input_tokens"`
	ContextWindow    int            `json:"context_window"`
	MaxOutputTokens  int            `json:"max_output_tokens"`
	InputBudget      int            `json:"input_budget"`
	Tokenizer        string         `json:"tokenizer"`
	Estimated        bool           `json:"estimated"`
	EstimationMethod string         `json:"estimation_method"`
	MessageTokens    []int          `json:"message_tokens"`
	ToolTokens       int            `json:"tool_tokens"`
	Media            MediaInfo      `json:"media"`
	Breakdown        TokenBreakdown `json:"breakdown"`
}

// estimatorName 返回已支持的估算器名称；当前只接受配置中的 heuristic。
func estimatorName(name string) (string, error) {
	normalized := strings.TrimSpace(name)
	if normalized != "heuristic" {
		return "", ErrUnsupportedTokenizer
	}
	return normalized, nil
}
