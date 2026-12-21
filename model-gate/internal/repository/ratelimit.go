// ratelimit.go 定义限流仓储接口。
// 接口由 middleware 调用、由 Redis 实现；不暴露客户端、Key 命名或 Lua 脚本细节。
package repository

import (
	"context"
	"time"
)

// RateLimitStore 按用户判断固定窗口额度。
// 允许时返回 allowed=true；达到上限时返回 allowed=false 与需要等待的 retryAfter。
// 返回错误表示无法确认额度，调用方必须 fail-closed，不能放行请求。
type RateLimitStore interface {
	// Allow 原子检查用户当前固定窗口额度并更新计数；放行时返回 (0, true, nil)，
	// 超限时返回需等待的 retryAfter 与 false，额度无法确认时返回 error。
	// userID 来自已认证身份，同一用户的全部 API Key 共享额度；出现 error 时调用方必须 fail-closed。
	Allow(ctx context.Context, userID string) (retryAfter time.Duration, allowed bool, err error)
}
