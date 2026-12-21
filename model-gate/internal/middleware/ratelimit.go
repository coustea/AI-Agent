// ratelimit.go 实现用户维度限流中间件。
// 中间件只负责读取认证身份、调用 repository.RateLimitStore 并映射 HTTP 响应；
// Redis 客户端、Key 命名和 Lua 脚本全部封装在 repository/redis。
package middleware

import (
	"net/http"
	"strconv"

	"github.com/coustea/ModelGate/internal/logger"
	"github.com/coustea/ModelGate/internal/repository"
	"github.com/coustea/ModelGate/internal/response"
	"github.com/gin-gonic/gin"
	"go.uber.org/zap"
)

// RateLimit 在 APIKeyAuth 之后执行：按 user_id 计数，同一用户的不同 API Key 使用同一额度，不同用户相互隔离。
// Redis 不可用或计数异常时 fail-closed 返回 503。
// store 为 nil 时构造阶段 panic 以尽早暴露装配错误；baseLog 可为 nil，经 logger.Default 回退静默日志。
// 身份缺失写 401、计数失败写 503、超限写 429，只有 store 明确放行才进入后续处理器；本函数不实现计数窗口。
func RateLimit(store repository.RateLimitStore, baseLog *zap.Logger) gin.HandlerFunc {
	if store == nil {
		// 装配期立即 panic，避免服务启动成功后每个请求才在调用 store.Allow 时触发空指针。
		panic("middleware: rate limit store is required")
	}
	// nil 日志器回退为静默日志器，保证错误路径不会因日志调用崩溃。
	log := logger.Default(baseLog)

	return func(c *gin.Context) {
		// 使用请求 Context 让 Redis 调用受客户端取消与超时约束。
		ctx := c.Request.Context()
		// 身份只能来自认证中间件写入的上下文；按 user_id 计数，不复用客户端可伪造的请求头。
		identity, ok := IdentityFrom(c)
		if !ok {
			// 未认证请求直接 Abort 并返回 401，不调用 store，避免污染 Redis 计数器或产生共享匿名额度。
			c.Abort()
			log.Error("rate limit identity missing", logger.RequestIDField(ctx))
			response.Error(c, http.StatusUnauthorized, "authentication required")
			return
		}
		// 限流只按当前认证用户的 user_id 计算，不同用户之间相互隔离。
		// store.Allow 原子检查并占用一次额度；同一用户不同 API Key 共用额度，后续 handler 失败也不会回滚计数。
		retryAfter, allowed, err := store.Allow(ctx, identity.UserID)
		if err != nil {
			// 无法确认剩余额度时停止转发，避免绕过限流。
			// 先 Abort 阻断后续处理，再记录内部错误并返回固定 503，不向客户端泄漏 Redis 细节。
			c.Abort()
			log.Error("rate limit check failed", logger.RequestIDField(ctx), zap.Error(err))
			response.Error(c, http.StatusServiceUnavailable, "rate limiter unavailable")
			return
		}
		if !allowed {
			// 配额耗尽时直接拒绝并 Abort，不进入下游 handler，也不在本层等待窗口重置。
			c.Abort()
			waitMS := retryAfter.Milliseconds()
			// 仓储约定超限时返回剩余等待时长；毫秒截断后夹到至少 1，避免零/负值生成 Retry-After: 0。
			if waitMS < 1 {
				waitMS = 1
			}
			// Retry-After 按整秒向上取整，避免客户端在窗口结束前重试。
			c.Header("Retry-After", strconv.FormatInt((waitMS+999)/1000, 10))
			// 通过 response.Error 写出 429，聊天协议路由会由 response 包统一归类为 rate_limit_error。
			response.Error(c, http.StatusTooManyRequests, "rate limit exceeded")
			return
		}
		// 只有 store 明确返回 allowed=true 才继续后续 handler；本层不修改请求或上下文。
		c.Next()
	}
}
