// openai.go 定义聊天接口共用的 OpenAI 协议错误体。

package response

import "net/http"

// OpenAIErrorBody 构造聊天接口在本地校验、异常恢复和上游连接失败时的协议错误。
func OpenAIErrorBody(status int, message string) any {
	kind := "internal_error"
	switch {
	case status == http.StatusTooManyRequests:
		kind = "rate_limit_error"
	case status >= 400 && status < 500:
		kind = "invalid_request_error"
	case status == http.StatusBadGateway:
		kind = "upstream_error"
	}
	type detail struct {
		Message string `json:"message"`
		Type    string `json:"type"`
	}
	return map[string]detail{"error": {Message: message, Type: kind}}
}
