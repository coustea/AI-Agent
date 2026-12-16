// Package middleware 提供访问日志、异常恢复、跨域处理、凭据校验和限流。
package middleware

import (
	"crypto/rand"
	"time"

	"github.com/coustea/ModelGate/internal/logger"
	"github.com/gin-gonic/gin"
	"go.uber.org/zap"
)

// 流中断时状态码可能仍是 200，Recovery 用这个标记通知 Logger。
const responseInterruptedKey = "response_interrupted"

// Logger 使用启动时注入的 Zap 记录每次请求的最终状态。
func Logger(log *zap.Logger) gin.HandlerFunc {
	return func(c *gin.Context) {
		start := time.Now()

		// 由网关生成请求 ID，客户端可用响应头中的 ID 查找对应日志。
		id := rand.Text()
		c.Header("X-Request-ID", id)

		// 让下游日志共享请求 ID，同时保留原请求的取消信号和截止时间。
		ctx := logger.WithRequestID(c.Request.Context(), id)
		c.Request = c.Request.WithContext(ctx)

		// 即使 Recovery 重新抛出流中断信号，defer 也会记录这次访问。
		defer logRequest(c, log, start)
		c.Next()
	}
}

// logRequest 只记录请求路径和必要字段，避免将查询参数或认证头写入访问日志。
func logRequest(c *gin.Context, log *zap.Logger, start time.Time) {
	provider := Provider(c)
	fields := []zap.Field{
		logger.RequestIDField(c.Request.Context()),
		zap.String("method", c.Request.Method),
		zap.String("path", c.Request.URL.Path),
		zap.Int("status", c.Writer.Status()),
		zap.Duration("latency", time.Since(start)),
		zap.String("client_ip", c.ClientIP()),
		zap.String("provider", provider),
		zap.Bool("response_interrupted", c.GetBool(responseInterruptedKey)),
	}
	if identity, ok := Identity(c); ok {
		fields = append(fields, zap.String("user_id", identity.UserID), zap.String("username", identity.Username))
		if identity.APIKeyID > 0 {
			fields = append(fields, zap.Int64("api_key_id", identity.APIKeyID))
		}
	}
	log.Info("http request", fields...)
}
