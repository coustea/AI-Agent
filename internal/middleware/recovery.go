// recovery.go 处理请求链路中的 panic，并保留标准库代理在响应中断时终止连接或流的行为。

package middleware

import (
	"net/http"

	"github.com/coustea/ModelGate/internal/logger"
	"github.com/gin-gonic/gin"
	"go.uber.org/zap"
)

// Recovery 捕获同步请求链路中的普通 panic，记录堆栈并在响应尚未写出时返回 500。
// 响应已经写出时停止后续处理；http.ErrAbortHandler 则继续抛给 HTTP 服务处理。
func Recovery(c *gin.Context) {
	// 在执行后续处理器前注册恢复逻辑，使同步请求链路中的 panic 能在这里捕获。
	defer func() {
		rec := recover()
		if rec == nil {
			return
		}
		// ReverseProxy 在响应体复制失败时使用该哨兵，不能把它当作普通业务 panic 吞掉。
		if rec == http.ErrAbortHandler {
			c.Set(responseInterruptedKey, true)
			// 交给 net/http 中止连接或 HTTP/2 流，避免截断响应被当作正常结束。
			panic(rec)
		}

		// 普通 panic 记录请求关联信息和当前堆栈，方便定位实际触发位置。
		logger.FromContext(c.Request.Context()).Error(
			"panic recovered",
			zap.Any("panic", rec),
			zap.Stack("stack"),
			zap.String("method", c.Request.Method),
			zap.String("path", c.Request.URL.Path),
			zap.String("client_ip", c.ClientIP()),
		)

		if c.Writer.Written() {
			// 响应已经写出，追加错误 JSON 会破坏客户端收到的内容。
			c.Set(responseInterruptedKey, true)
			c.Abort()
			return
		}

		// 尚未写出响应时返回统一的 500 JSON，并停止后续处理器，避免暴露内部 panic 内容。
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
