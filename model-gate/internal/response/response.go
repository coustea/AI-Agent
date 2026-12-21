// Package response 统一网关的响应写出：普通 JSON 接口使用 Success/Error 的 {code,message,data} 信封，
// /v1/chat/completions 使用 OpenAI 协议错误体；NormalizeUpstreamError 将上游非 2xx 转为同一 OpenAI 错误体。
// 本包只负责协议形状、JSON 编码与响应头清理，不决定业务状态码或具体错误文案。
package response

import (
	"encoding/json"
	"fmt"
	"net/http"
	"strconv"
	"strings"
	"unicode/utf8"

	"github.com/gin-gonic/gin"
)

const (
	// maxUpstreamMessageRunes 限制归一化后上游错误消息的字符数，防止异常响应撑大网关错误体。
	maxUpstreamMessageRunes = 512
	// maxUpstreamCodeRunes 限制上游错误码长度，避免不可信 code 无限膨胀。
	maxUpstreamCodeRunes = 64
)

// Body 是普通 JSON 接口统一使用的成功/失败信封。
// 成功时 Code 为 0、Message 为 ok；失败时 Code 为 HTTP 状态码、Data 为 null。
type Body struct {
	Code    int    `json:"code"`
	Message string `json:"message"`
	Data    any    `json:"data"`
}

// ErrorBody 是聊天协议端点统一使用的 OpenAI 兼容错误体。
type ErrorBody struct {
	Error ErrorDetail `json:"error"`
}

// ErrorDetail 描述 OpenAI 错误体中的消息、固定分类和可选稳定错误码。
type ErrorDetail struct {
	Message string `json:"message"`
	Type    string `json:"type"`
	Code    string `json:"code,omitempty"`
}

// openAIErrorKey 是 Gin Context 中标记 OpenAI 错误体协议的私有键类型，空结构体键值避免与其他上下文键冲突。
type openAIErrorKey struct{}

// UseOpenAIErrors 将当前路由标记为 OpenAI 错误体协议，仅用于 /v1/chat/completions 这类聊天协议端点。
// 作为中间件使用时需先于后续处理器注册：先设置标记再调用 c.Next()，确保认证、限流与处理器写出的错误都采用 OpenAI 形状。
func UseOpenAIErrors(c *gin.Context) {
	// 先打标记再进入后续处理器，使整条链路共享同一错误体协议。
	EnableOpenAIErrors(c)
	// 手动执行后续处理器；本函数自身不写响应。
	c.Next()
}

// EnableOpenAIErrors 把当前请求标记为 OpenAI 错误体协议；NoMethod 等组外处理器在需要时单独调用。
// 只影响 Error 对错误体形状的选择，不改变普通成功信封的编码。
func EnableOpenAIErrors(c *gin.Context) {
	// 使用私有键写入 Gin Context，后续 Error 据此切换为 OpenAI 错误体。
	c.Set(openAIErrorKey{}, true)
}

// Success 写出普通 JSON 接口的统一成功信封，并设置统一 JSON 响应头与准确长度。
// 编码在写响应头前完成；data 无法序列化时回退为 500 信封错误，避免留下半截响应。
// Success 不检查 OpenAI 错误体标记，始终写出普通接口信封，调用方需保证只用于普通 JSON 接口。
func Success(c *gin.Context, status int, data any) {
	// 成功信封 Code 保持零值 0、Message 固定 ok；在写响应头前完成编码。
	body, err := json.Marshal(Body{Message: "ok", Data: data})
	if err != nil {
		// data 含不可编码值（如函数、通道或循环引用）时改写为 500 信封，避免发出半截 200 响应。
		status = http.StatusInternalServerError
		body = marshalBody(Body{Code: status, Message: "internal server error"})
	}
	// 统一底层写出会设置 JSON 头与准确 Content-Length 后再写状态码和正文。
	writeJSONBytes(c.Writer, status, body)
}

// Error 写出失败响应：普通 JSON 接口写信封错误，聊天协议路由写 OpenAI 错误体。
func Error(c *gin.Context, status int, message string) {
	// 当前请求上下文带 OpenAI 标记时写聊天协议错误体，稳定 code 留空。
	if _, ok := c.Get(openAIErrorKey{}); ok {
		OpenAIError(c.Writer, status, message, "")
		return
	}
	// 普通接口失败信封 Code 使用 HTTP 状态码，Data 保持 nil 序列化为 null。
	writeJSONBytes(c.Writer, status, marshalBody(Body{Code: status, Message: message}))
}

// OpenAIError 是聊天协议端点的统一错误写出入口；code 为可选稳定错误码。
// status 为返回客户端的 HTTP 状态码，message 与 code 原样写入 ErrorDetail，type 由状态码统一推导。
func OpenAIError(w http.ResponseWriter, status int, message, code string) {
	// 由状态码推导统一 type 并编码 OpenAI 错误体；code 为空时由 omitempty 省略。
	writeJSONBytes(w, status, marshalErrorBody(errorBody(status, message, code)))
}

// NormalizeUpstreamError 把上游非 2xx 响应归一化为聊天协议的 OpenAI 错误体。
// 上游 4xx/429/5xx 状态保持不变；3xx 等非 4xx/5xx 的非 2xx 视为上游协议异常并转为 502。
// 消息优先从常见 JSON 字段提取并限制长度，无法提取时使用带原始状态码的通用消息。
// 返回值是归一化后的状态码与已序列化的 OpenAI 错误体 JSON 字节。
func NormalizeUpstreamError(status int, rawBody []byte) (int, []byte) {
	// 保留原始状态码，仅用于上游未提供消息时拼出可诊断的兜底提示。
	originalStatus := status
	// 优先从上游 JSON 提取 message 与 code；非 JSON 或结构不符时返回空串走兜底消息。
	message, code := extractUpstreamError(rawBody)
	if status < 400 || status > 599 {
		// 仅 400-599 可安全透传；3xx 重定向等非 4xx/5xx 状态不能作为网关错误码，统一按上游协议异常转为 502。
		status = http.StatusBadGateway
	}
	if message == "" {
		// 上游未给出可用错误消息时用原始状态码构造通用消息，既避免空 message 也便于排查。
		message = fmt.Sprintf("upstream returned status %d", originalStatus)
	}
	detail := ErrorDetail{
		Message: message,
		Type:    upstreamErrorType(status),
		Code:    code,
	}
	// 返回归一化状态码与统一 OpenAI 错误体 JSON，调用方据此原样写出。
	return status, marshalErrorBody(ErrorBody{Error: detail})
}

// writeJSONBytes 是 JSON 响应的唯一底层写出点：清理残留编码头，设置统一 Content-Type/Length 后写状态码和正文。
func writeJSONBytes(w http.ResponseWriter, status int, body []byte) {
	header := w.Header()
	// 上游响应转错误时 Header 可能仍带旧响应的压缩与长度说明；不清理会让客户端按错误编码解析新 JSON。
	header.Del("Content-Encoding")
	// 同时移除残留 Transfer-Encoding，避免与新设置的 Content-Length 形成冲突的分帧说明。
	header.Del("Transfer-Encoding")
	// 统一 JSON 内容类型与字符集，并按实际字节数设置长度，保证客户端完整读取响应。
	header.Set("Content-Type", "application/json; charset=utf-8")
	header.Set("Content-Length", strconv.Itoa(len(body)))
	w.WriteHeader(status)
	// Header 已完整设置后再写正文；写入失败通常表示客户端已断开，调用方无补救路径，因此忽略错误。
	_, _ = w.Write(body)
}

// errorBody 构造本地聊天协议错误体；type 由 HTTP 状态码统一推导，避免各调用方写出不同分类。
func errorBody(status int, message, code string) ErrorBody {
	// 本地错误的分类完全由状态码决定，调用方无法传入自定义 type。
	return ErrorBody{Error: ErrorDetail{
		Message: message,
		Type:    errorType(status),
		Code:    code,
	}}
}

// statusErrorType 统一 429 限流与 4xx 请求错误的分类；未匹配时返回空串由调用方选择兜底类型。
func statusErrorType(status int) string {
	// 429 也满足 4xx 条件，必须先单独匹配为限流分类。
	switch {
	case status == http.StatusTooManyRequests:
		return "rate_limit_error"
	case status >= 400 && status < 500:
		return "invalid_request_error"
	default:
		return ""
	}
}

// errorType 保持既有聊天错误分类：429 限流、4xx 请求错误、502 上游传输失败，其余为内部错误。
func errorType(status int) string {
	// 先复用 429/4xx 分类，避免与 statusErrorType 规则漂移。
	if kind := statusErrorType(status); kind != "" {
		return kind
	}
	if status == http.StatusBadGateway {
		// 502 表示网关到上游的传输失败，单独归为 upstream_error。
		return "upstream_error"
	}
	// 其余状态（通常是 5xx 内部错误）统一标为 internal_error。
	return "internal_error"
}

// upstreamErrorType 按上游状态分类：429 仍表示限流，4xx 表示上游拒绝请求，其余 5xx 统一标为上游错误。
func upstreamErrorType(status int) string {
	// 4xx/429 分类与本地错误保持一致，使客户端可按相同字段处理。
	if kind := statusErrorType(status); kind != "" {
		return kind
	}
	// 归一化后剩余状态为 5xx，统一表示上游错误。
	return "upstream_error"
}

// marshalBody 编码普通接口信封；字段简单，正常不会失败，失败时返回固定兜底 JSON 保持合法信封形状。
func marshalBody(body Body) []byte {
	// 正常字段都是简单类型不会失败；保留兜底分支避免写出空响应体。
	encoded, err := json.Marshal(body)
	if err != nil {
		// 兜底文本与普通信封形状一致（code/message/data），客户端无需特殊解析。
		return []byte(`{"code":500,"message":"internal server error","data":null}`)
	}
	return encoded
}

// marshalErrorBody 编码 OpenAI 错误体；字段全是字符串，正常不会失败，失败时返回固定兜底 JSON。
func marshalErrorBody(body ErrorBody) []byte {
	// 正常字段都是字符串不会失败；保留兜底分支避免写出空响应体。
	encoded, err := json.Marshal(body)
	if err != nil {
		// 兜底 JSON 保持 OpenAI error 对象形状，包含 message 与 type 字段。
		return []byte(`{"error":{"message":"internal server error","type":"internal_error"}}`)
	}
	return encoded
}

// extractUpstreamError 从上游 JSON 错误体提取可见消息与可选 code，兼容 OpenAI 嵌套错误和常见平面字段。
// rawBody 为空或顶层不是 JSON 对象时返回空串；返回值已去空白并按常量上限截断。
func extractUpstreamError(rawBody []byte) (message, code string) {
	if len(rawBody) == 0 {
		// 空响应体直接放弃提取，交由调用方用状态码构造兜底消息。
		return "", ""
	}
	var fields map[string]json.RawMessage
	if err := json.Unmarshal(rawBody, &fields); err != nil {
		// 只接受 JSON 对象；数组、标量或非法 JSON 无法按字段提取，直接返回空结果。
		return "", ""
	}
	if rawError, ok := fields["error"]; ok {
		// 优先解析 OpenAI 风格 {"error": {...}} 嵌套结构，message 与 code 可同时存在。
		var nested map[string]json.RawMessage
		if err := json.Unmarshal(rawError, &nested); err == nil && nested != nil {
			if rawMessage, exists := nested["message"]; exists {
				// 仅接受字符串 message；非字符串类型忽略，避免把任意 JSON 结构拼进错误消息。
				var text string
				if json.Unmarshal(rawMessage, &text) == nil {
					message = text
				}
			}
			if rawCode, exists := nested["code"]; exists {
				// code 可能是字符串或数字，用标量解析避免类型不符导致整个 error 对象解析失败。
				code = scalarText(rawCode)
			}
		}
		if message == "" {
			// 兼容 {"error": "..."} 纯字符串形式，仅在前面的嵌套对象未提供消息时使用。
			var text string
			if err := json.Unmarshal(rawError, &text); err == nil {
				message = text
			}
		}
	}
	if message == "" {
		// 兼容常见平面错误体：依次尝试 message、detail 字符串字段，命中即停止。
		for _, key := range []string{"message", "detail"} {
			var text string
			raw, ok := fields[key]
			if ok && json.Unmarshal(raw, &text) == nil {
				message = text
				break
			}
		}
	}
	if code == "" {
		// 顶层 code 仅在嵌套结构未提供时使用，并同样支持字符串或数字标量。
		if raw, ok := fields["code"]; ok {
			code = scalarText(raw)
		}
	}
	// 统一去空白并按字符数截断消息与错误码，防止异常上游放大网关错误体。
	return truncateText(message, maxUpstreamMessageRunes), truncateText(code, maxUpstreamCodeRunes)
}

// scalarText 提取字符串或 JSON 数字作为错误码；上游常把数字状态码放进 code 字段，
// 用结构体 string 解码会连带丢失同对象的 message，因此按原始 JSON 标量读取。
// 其他 JSON 类型（对象、数组、布尔、null）或非法输入返回空串。
func scalarText(raw json.RawMessage) string {
	var text string
	if json.Unmarshal(raw, &text) == nil {
		// 字符串标量直接解码返回。
		return text
	}
	// 非字符串时按原始 JSON 标量解析，并用 UseNumber 保留数字字面量而非转成 float64。
	decoder := json.NewDecoder(strings.NewReader(string(raw)))
	decoder.UseNumber()
	var value any
	if err := decoder.Decode(&value); err != nil {
		// 解析失败时返回空串，不把非法片段写进错误码。
		return ""
	}
	if number, ok := value.(json.Number); ok {
		// 仅接受数字标量；布尔、null、对象与数组一律忽略。
		return number.String()
	}
	return ""
}

// truncateText 去除首尾空白并按字符数截断，避免异常上游用超长错误体撑大网关响应。
func truncateText(value string, maxRunes int) string {
	// 去首尾空白，避免纯空白消息被当成有效错误内容。
	value = strings.TrimSpace(value)
	// 按 rune 而非字节判断长度，保证中文等多字节字符不被截断成非法 UTF-8。
	if utf8.RuneCountInString(value) <= maxRunes {
		return value
	}
	// 仅在超长时转换为 rune 切片，正常短消息避免额外分配。
	runes := []rune(value)
	return string(runes[:maxRunes])
}
