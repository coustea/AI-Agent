// ratelimit.go 使用 Redis 固定时间窗口按用户限制模型请求总数。
package middleware

import (
	"net/http"
	"strconv"
	"time"

	"github.com/coustea/ModelGate/internal/logger"
	"github.com/coustea/ModelGate/internal/response"
	"github.com/gin-gonic/gin"
	"github.com/redis/go-redis/v9"
	"go.uber.org/zap"
)

const rateLimitKeyPrefix = "ratelimit:user:"

// Redis 原子执行判断和计数。返回 0 表示放行，正数表示需要等待的毫秒数。
var fixedWindow = redis.NewScript(`
local ttl = redis.call("PTTL", KEYS[1])
if ttl < 0 then
    -- 计数器不存在或缺少过期时间时，从本次请求开始计时。
    redis.call("SET", KEYS[1], 1, "PX", ARGV[2])
    return 0
end

-- 额度耗尽时只返回剩余等待时间，不增加计数。
local count = tonumber(redis.call("GET", KEYS[1]))
if not count then
    return redis.error_reply("ERR rate limit counter is not a number")
end
if count >= tonumber(ARGV[1]) then
    return math.max(1, ttl)
end

-- 只增加计数，保留原窗口的截止时间。
redis.call("INCR", KEYS[1])
return 0
`)

// RateLimit 在 APIKeyAuth 之后执行，同一用户的所有 API Key 共用同一份额度。
func RateLimit(rdb *redis.Client, limit int, window time.Duration, baseLog *zap.Logger) gin.HandlerFunc {
	if rdb == nil {
		panic("middleware: redis client is required")
	}
	if limit <= 0 {
		panic("middleware: rate limit must be greater than zero")
	}
	windowMS := window.Milliseconds()
	if windowMS <= 0 {
		panic("middleware: rate limit window must be at least 1ms")
	}
	log := logger.Default(baseLog)

	return func(c *gin.Context) {
		ctx := c.Request.Context()
		identity, ok := Identity(c)
		if !ok {
			c.Abort()
			log.Error("rate limit identity missing", logger.RequestIDField(ctx))
			response.Error(c, http.StatusUnauthorized, "authentication required")
			return
		}
		// 使用稳定的用户 UUID 而非可重名的 username 作为计数标识。
		counter := []string{rateLimitKeyPrefix + identity.UserID}
		// 由 Redis 原子完成额度检查和计数，防止并发请求超额放行。
		waitMS, err := fixedWindow.Run(ctx, rdb, counter, limit, windowMS).Int64()
		if err != nil {
			// 无法确认剩余额度时停止转发，避免绕过限流。
			c.Abort()
			log.Error("rate limit check failed", logger.RequestIDField(ctx), zap.Error(err))
			response.Error(c, http.StatusServiceUnavailable, "rate limiter unavailable")
			return
		}
		if waitMS > 0 {
			c.Abort()
			// Retry-After 按整秒向上取整，避免客户端在窗口结束前重试。
			c.Header("Retry-After", strconv.FormatInt((waitMS+999)/1000, 10))
			response.Error(c, http.StatusTooManyRequests, "rate limit exceeded")
			return
		}
		c.Next()
	}
}
