// Package response 定义网关 HTTP Handler 共用的 JSON 响应。
package response

import (
	"net/http"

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
	if value, ok := c.Get(errorFormatKey{}); ok {
		format := value.(ErrorFormatter)
		c.JSON(status, format(status, message))
		return
	}
	c.JSON(status, Body{Code: status, Message: message})
}

type errorFormatKey struct{}

// ErrorFormatter 根据 HTTP 状态码和消息构造协议要求的错误体。
type ErrorFormatter func(status int, message string) any

// WithErrorFormat 为遵循外部协议的路由指定错误格式，异常恢复也沿用该格式。
func WithErrorFormat(format ErrorFormatter) gin.HandlerFunc {
	return func(c *gin.Context) {
		c.Set(errorFormatKey{}, format)
		c.Next()
	}
}
