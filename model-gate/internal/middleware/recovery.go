// recovery.go 处理普通 panic，并保留标准库反向代理中断连接或流的行为。
package middleware

import (
	"net/http"

	"github.com/coustea/ModelGate/internal/logger"
	"github.com/coustea/ModelGate/internal/response"
	"github.com/gin-gonic/gin"
	"go.uber.org/zap"
)

// Recovery 在请求链上捕获 panic，响应尚未写出时返回 500。
func Recovery(log *zap.Logger) gin.HandlerFunc {
	return func(c *gin.Context) {
		defer recoverRequest(c, log)
		c.Next()
	}
}

// recoverRequest 必须直接交给 defer 调用，才能捕获下游处理器的 panic。
func recoverRequest(c *gin.Context, log *zap.Logger) {
	rec := recover()
	if rec == nil {
		return
	}

	// 停止后续处理器，避免恢复后继续执行同一路由上的业务逻辑。
	c.Abort()

	// 交给 net/http 中止连接或 HTTP/2 流，避免截断的 SSE 被当作正常结束。
	if rec == http.ErrAbortHandler {
		c.Set(responseInterruptedKey, true)
		panic(rec)
	}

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
		c.Set(responseInterruptedKey, true)
		return
	}

	// 由当前路由决定返回通用错误体还是 OpenAI 格式的错误体。
	response.Error(c, http.StatusInternalServerError, "internal server error")
}
