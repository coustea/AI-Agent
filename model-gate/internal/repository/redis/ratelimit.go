// ratelimit.go 实现 Redis 固定时间窗口限流仓储。
// Redis 客户端、Key 命名、Lua 脚本和 TTL 处理全部封装在这里；
// HTTP 限流中间件只消费本仓储返回的放行结果与等待时间。
package redis

import (
	"context"
	"errors"
	"fmt"
	"time"

	"github.com/coustea/ModelGate/internal/repository"
	goredis "github.com/redis/go-redis/v9"
)

const rateLimitKeyPrefix = "ratelimit:user:"

// fixedWindowScript 原子执行额度检查与计数。返回 0 表示放行，正数表示需要等待的毫秒数。
// KEYS[1] 为用户计数键，ARGV[1] 为允许额度，ARGV[2] 为窗口毫秒数；PTTL 与计数在单次脚本执行内原子完成，
// 避免客户端 GET/INCR 之间的竞态，也保证并发请求不会突破固定窗口上限。
var fixedWindowScript = goredis.NewScript(`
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

// RateLimitRepository 使用 Redis 固定窗口按 user 限制模型请求总数。
type RateLimitRepository struct {
	client *goredis.Client
	limit  int64
	window time.Duration
}

// 编译期确认仓储实现满足限流接口。
var _ repository.RateLimitStore = (*RateLimitRepository)(nil)

// NewRateLimitRepository 校验客户端依赖与正数额度/窗口并创建 Redis 仓储。
// 非正额度会在空窗口分支被 Lua 当作允许一次请求，因此必须在构造时拒绝。
// 参数非法时返回明确错误；成功返回的仓储复用外部传入的 client，不接管其生命周期。
func NewRateLimitRepository(client *goredis.Client, limit int, window time.Duration) (*RateLimitRepository, error) {
	if client == nil {
		// nil 客户端会让 Allow 调用脚本时触发空指针，必须在构造阶段拒绝。
		return nil, errors.New("redis client is required")
	}
	if limit <= 0 {
		// Lua 在空窗口分支先 SET 放行一次，非正额度会破坏上限语义，必须在此拦截。
		return nil, errors.New("rate limit must be positive")
	}
	if window.Milliseconds() <= 0 {
		// 窗口转毫秒后必须为正，否则脚本内 SET PX 收到 0 或负值会报错，导致限流检查持续失败。
		return nil, errors.New("rate limit window must be at least 1ms")
	}
	// limit 转为 int64 与 Lua 数值参数对齐；window 保留 Duration，Allow 时再取毫秒传入脚本。
	return &RateLimitRepository{client: client, limit: int64(limit), window: window}, nil
}

// Allow 原子检查和增加用户计数器；按 user_id 计数，不同用户相互隔离。
// 无法确认额度时返回错误，调用方必须 fail-closed。
func (r *RateLimitRepository) Allow(ctx context.Context, userID string) (time.Duration, bool, error) {
	// 固定前缀加 user_id 形成计数键，不同用户相互隔离；同一用户的多个 API Key 共用同一额度。
	key := rateLimitKeyPrefix + userID
	// 单次脚本执行原子完成检查与递增，limit 与窗口毫秒作为 ARGV 传入；waitMS=0 表示放行。
	waitMS, err := fixedWindowScript.Run(ctx, r.client, []string{key}, r.limit, r.window.Milliseconds()).Int64()
	if err != nil {
		// 网络、超时或脚本错误都包装返回，middleware 据此失败关闭返回 503，不猜测额度。
		return 0, false, fmt.Errorf("rate limit check failed: %w", err)
	}
	if waitMS > 0 {
		// 正数表示已超限且未追加计数，转换为等待时长供 Retry-After 向上取整为秒。
		return time.Duration(waitMS) * time.Millisecond, false, nil
	}
	// 只有 waitMS==0 才放行，确保达到上限后的请求不会继续增加计数。
	return 0, true, nil
}
