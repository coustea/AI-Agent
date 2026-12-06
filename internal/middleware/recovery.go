package middleware

import (
	"net/http"

	"github.com/gin-gonic/gin"
	"go.uber.org/zap"
)

func Recovery(c *gin.Context) {
	defer func() {
		rec := recover()
		if rec == nil {
			return
		}

		zap.L().Error(
			"panic recovered",
			zap.Any("panic", rec),
			zap.Stack("stack"),
			zap.String("method", c.Request.Method),
			zap.String("path", c.Request.URL.Path),
			zap.String("client_ip", c.ClientIP()),
		)

		if c.Writer.Written() {
			// 响应已经写出，追加错误 JSON 会破坏客户端收到的内容。
			c.Abort()
			return
		}

		c.AbortWithStatusJSON(
			http.StatusInternalServerError,
			gin.H{
				"error": gin.H{
					"message": "internal server error",
					"type":    "internal_error",
				},
			},
		)
	}()

	c.Next()
}
