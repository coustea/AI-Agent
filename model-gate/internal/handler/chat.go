// chat.go 负责 Chat Completions 的 HTTP 解析：校验请求体、模型字段、stream 与身份信息。
// 模型解析、预算、协议适配和转发由 model.Gateway 完成，本文件不直接操作 UsageRecord。
package handler

import (
	"encoding/json"
	"errors"
	"net/http"
	"strings"

	"github.com/coustea/ModelGate/internal/logger"
	"github.com/coustea/ModelGate/internal/middleware"
	"github.com/coustea/ModelGate/internal/model"
	"github.com/coustea/ModelGate/internal/response"
	"github.com/gin-gonic/gin"
)

// ChatCompletions 解析请求并交给模型网关执行。
func ChatCompletions(gateway *model.Gateway) gin.HandlerFunc {
	return func(c *gin.Context) {
		ctx := c.Request.Context()
		var fields map[string]json.RawMessage
		body, err := decodeJSONBody(c, maxChatRequestBytes, &fields, false)
		if err != nil {
			respondBodyError(c, err)
			return
		}
		if fields == nil {
			response.Error(c, http.StatusBadRequest, "invalid request body")
			return
		}
		var modelName string
		if raw, ok := fields["model"]; !ok || json.Unmarshal(raw, &modelName) != nil || strings.TrimSpace(modelName) == "" {
			response.Error(c, http.StatusBadRequest, "model is required")
			return
		}
		modelName = strings.TrimSpace(modelName)
		fields["model"] = mustJSONString(modelName)

		// stream 决定网关是否按 SSE 解析响应，必须在转发前严格校验，避免类型错误被当成 false。
		var requestStream bool
		if raw, ok := fields["stream"]; ok {
			var streamFlag *bool
			if err := json.Unmarshal(raw, &streamFlag); err != nil || streamFlag == nil {
				response.Error(c, http.StatusBadRequest, "stream must be boolean")
				return
			}
			requestStream = *streamFlag
		}

		var userID string
		var apiKeyID int64
		if identity, ok := middleware.Identity(c); ok {
			userID = identity.UserID
			apiKeyID = identity.APIKeyID
		}
		provider, err := gateway.Chat(ctx, model.ChatRequest{
			Request:   c.Request,
			Body:      body,
			Fields:    fields,
			Model:     modelName,
			Stream:    requestStream,
			UserID:    userID,
			APIKeyID:  apiKeyID,
			RunID:     c.GetHeader("X-Run-ID"),
			CallID:    c.GetHeader("X-Call-ID"),
			RequestID: logger.RequestID(ctx),
		}, c.Writer)
		if provider != "" {
			middleware.SetProvider(c, provider)
		}
		if err == nil {
			return
		}
		// 流式响应已经写出时只能结束连接，不能追加 JSON 错误体破坏原有内容。
		if c.Writer.Written() {
			return
		}
		var runtimeErr *model.Error
		if errors.As(err, &runtimeErr) {
			response.Error(c, runtimeErr.Status, runtimeErr.Message)
			return
		}
		response.Error(c, http.StatusInternalServerError, "internal server error")
	}
}

// mustJSONString 把模型名编码为 JSON 字符串。
func mustJSONString(value string) json.RawMessage {
	encoded, _ := json.Marshal(value)
	return encoded
}
