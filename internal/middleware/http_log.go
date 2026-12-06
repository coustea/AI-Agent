// Package middleware 提供请求日志和 panic 恢复中间件，统一记录请求标识、执行结果与异常信息。
package middleware

import (
	"crypto/rand"
	"strings"
	"time"

	"github.com/coustea/ModelGate/internal/logger"
	"github.com/gin-gonic/gin"
	"go.uber.org/zap"
)

const responseInterruptedKey = "response_interrupted"

// HTTPLog 为请求生成 ID 并注入日志器，在请求结束或 panic 栈展开时记录访问日志。
// 应注册在 Recovery 之前，以记录恢复后的响应状态及中断标记。
func HTTPLog(c *gin.Context) {
	start := time.Now()
	// 网关独立生成请求 ID 并返回给客户端，方便根据一次调用查找整条日志链路。
	id := rand.Text()
	c.Header("X-Request-ID", id)
	// 保留原请求的取消信号和截止时间，同时附加带有请求 ID 的日志器。
	c.Request = c.Request.WithContext(logger.WithRequestID(c.Request.Context(), id))

	// defer 在正常返回和 panic 向外传播时都会执行，SSE 中途断开也能留下访问日志。
	defer func() {
		// 等下游处理结束后再读取状态和耗时；流式请求的耗时包含整个转发过程。
		logger.FromContext(c.Request.Context()).Info(
			"http request",
			zap.String("method", c.Request.Method),
			zap.String("path", c.Request.URL.Path),
			zap.Int("status", c.Writer.Status()),
			zap.Duration("latency", time.Since(start)),
			zap.String("client_ip", c.ClientIP()),
			zap.String("provider", strings.TrimSpace(c.GetHeader("X-Provider"))),
			// 已写出 200 的响应仍可能中断，必须结合此标记判断是否完整结束。
			zap.Bool("response_interrupted", c.GetBool(responseInterruptedKey)),
		)
	}()

	// 进入后续 Recovery 和业务处理函数，返回或栈展开时再执行上面的日志收尾。
	c.Next()
}
