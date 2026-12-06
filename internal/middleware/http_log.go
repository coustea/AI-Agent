package middleware

import (
	"time"

	"github.com/gin-gonic/gin"
	"go.uber.org/zap"
)

func HTTPLog(c *gin.Context) {
	start := time.Now()

	c.Next()

	zap.L().Info(
		"http request",
		zap.String("method", c.Request.Method),
		zap.String("path", c.Request.URL.Path),
		zap.Int("status", c.Writer.Status()),
		zap.Duration("latency", time.Since(start)),
		zap.String("client_ip", c.ClientIP()),
		zap.String("provider", c.GetHeader("X-Provider")),
	)
}
