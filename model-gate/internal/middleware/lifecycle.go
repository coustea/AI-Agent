// lifecycle.go 统一管理请求 ID、供应商上下文、异常恢复和最终访问日志，避免多个中间件通过 Context 传递响应状态。
package middleware

import (
	"crypto/rand"
	"net/http"
	"time"

	"github.com/coustea/ModelGate/internal/logger"
	"github.com/coustea/ModelGate/internal/response"
	"github.com/gin-gonic/gin"
	"go.uber.org/zap"
)

const providerContextKey = "modelgate.provider"

// SetProvider 记录按模型路由后实际选择的供应商，供访问日志使用。
func SetProvider(c *gin.Context, provider string) {
	c.Set(providerContextKey, provider)
}

// Provider 读取模型请求实际路由到的供应商，未经过模型路由时返回空字符串。
func Provider(c *gin.Context) string {
	provider, _ := c.Get(providerContextKey)
	name, _ := provider.(string)
	return name
}

// RequestLifecycle 生成请求 ID 并记录最终访问日志，同时捕获普通 panic、保留流中断语义。
// 它必须注册为最外层中间件：只有包住后续全部处理器，defer 才能看到最终状态并处理任意 panic。
func RequestLifecycle(log *zap.Logger) gin.HandlerFunc {
	return func(c *gin.Context) {
		start := time.Now()

		// 由网关生成请求 ID，客户端可用响应头中的 ID 查找对应日志。
		id := rand.Text()
		c.Header("X-Request-ID", id)

		// 让下游日志共享请求 ID，同时保留原请求的取消信号和截止时间。
		ctx := logger.WithRequestID(c.Request.Context(), id)
		c.Request = c.Request.WithContext(ctx)

		// 中断标记只在本中间件的收尾逻辑中维护，不再依赖跨中间件的 Context 键。
		interrupted := false
		defer func() {
			rec := recover()
			if rec == http.ErrAbortHandler {
				// 交还给 net/http 中止连接或 HTTP/2 流，避免截断的 SSE 被当作正常结束。
				c.Abort()
				interrupted = true
				logRequest(c, log, start, interrupted)
				panic(rec)
			}
			if rec != nil {
				// 停止后续处理器，避免恢复后继续执行同一路由上的业务逻辑。
				c.Abort()

				// 异常详情和堆栈只写入服务端日志，用请求 ID 关联访问日志。
				log.Error("panic recovered",
					logger.RequestIDField(c.Request.Context()),
					zap.Any("panic", rec),
					zap.Stack("stack"),
					zap.String("method", c.Request.Method),
					zap.String("path", c.Request.URL.Path),
					zap.String("client_ip", c.ClientIP()),
				)

				if c.Writer.Written() {
					// 已经写出部分响应时，追加错误 JSON 会破坏原有内容。
					interrupted = true
				} else {
					// 由当前路由决定返回通用错误体还是 OpenAI 格式的错误体。
					response.Error(c, http.StatusInternalServerError, "internal server error")
				}
			}
			logRequest(c, log, start, interrupted)
		}()
		c.Next()
	}
}

// logRequest 只记录请求路径和必要字段，避免将查询参数或认证头写入访问日志。
func logRequest(c *gin.Context, log *zap.Logger, start time.Time, interrupted bool) {
	provider := Provider(c)
	fields := []zap.Field{
		logger.RequestIDField(c.Request.Context()),
		zap.String("method", c.Request.Method),
		zap.String("path", c.Request.URL.Path),
		zap.Int("status", c.Writer.Status()),
		zap.Duration("latency", time.Since(start)),
		zap.String("client_ip", c.ClientIP()),
		zap.String("provider", provider),
		zap.Bool("response_interrupted", interrupted),
	}
	if identity, ok := Identity(c); ok {
		fields = append(fields, zap.String("user_id", identity.UserID), zap.String("username", identity.Username))
		if identity.APIKeyID > 0 {
			fields = append(fields, zap.Int64("api_key_id", identity.APIKeyID))
		}
	}
	log.Info("http request", fields...)
}
