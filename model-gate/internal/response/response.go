// Package response 定义网关 HTTP Handler 共用的 JSON 响应。
package response

import (
	"net/http"

	"github.com/coustea/ModelGate/internal/apierror"
	"github.com/gin-gonic/gin"
)

// Body 是普通接口的响应体。成功时 Code 为 0，失败时 Code 为 HTTP 状态码。
type Body struct {
	Code    int    `json:"code"`
	Message string `json:"message"`
	Data    any    `json:"data"`
}

// Success 使用调用方指定的 HTTP 状态码返回业务数据。
func Success(c *gin.Context, status int, data any) {
	c.JSON(status, Body{Message: "ok", Data: data})
	// Gin 编码失败时尚未提交响应，可以返回结构化的 500。
	if !c.Writer.Written() {
		Error(c, http.StatusInternalServerError, "internal server error")
	}
}

// Error 返回错误消息，普通接口的 data 为 null。
func Error(c *gin.Context, status int, message string) {
	if _, ok := c.Get(openAIErrorKey{}); ok {
		c.JSON(status, apierror.OpenAIErrorBody(status, message))
		return
	}
	c.JSON(status, Body{Code: status, Message: message})
}

type openAIErrorKey struct{}

// EnableOpenAIErrors marks the current route as an OpenAI-format endpoint.
// It is exported for NoRoute/NoMethod handlers, which run outside v1 middleware.
func EnableOpenAIErrors(c *gin.Context) {
	c.Set(openAIErrorKey{}, true)
}

// UseOpenAIErrors 让对话处理器和异常恢复共用 OpenAI 格式的错误体。
func UseOpenAIErrors(c *gin.Context) {
	EnableOpenAIErrors(c)
	c.Next()
}
