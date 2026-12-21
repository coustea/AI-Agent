// usage.go 定义模型调用计量仓储接口。
// 接口使用 model 层的数据结构；原子条件更新与聚合 SQL 由 repository/mysql 实现，
// 调用状态机、租约计时和 Token 不变量仍由 metering/service 决定。
package repository

import (
	"context"
	"time"

	"github.com/coustea/ModelGate/internal/model"
)

// UsageStore 是调用生命周期（Pending、租约、终态结算、过期回收）需要的原子仓储操作。
// 所有单条条件更新都带 scope 与 pending 条件，多实例并发时不会覆盖其它进程已终结的记录；
// 单条条件更新返回 false 表示条件未命中（记录不存在、已不是 pending 或租约条件不满足），由业务层决定冲突语义；
// 批量 UpdateExpiredPendingAsUnknown 不带 scope、返回受影响行数，仅处理租约已过期的 pending 行。
type UsageStore interface {
	// CreatePending 插入一条 pending 记录并回填 ID；带非空 Call-ID 且唯一键冲突时返回 (false, nil)，
	// 由业务层重读既有记录做幂等判定，其他错误（含无法确认是否落库）必须返回 error 使调用方失败关闭。
	CreatePending(ctx context.Context, record *model.UsageRecord) (bool, error)
	// FindCall 在 scope（user_id 与 api_key_id）内按 call_id 读取记录；不存在返回 (nil, nil)。
	// 唯一约束是 (api_key_id, call_id)，实现不得只按 call_id 跨 Key 查询。
	FindCall(ctx context.Context, scope model.UsageScope, callID string) (*model.UsageRecord, error)
	// UpdatePendingAsUnknownIfExpired 仅当 scope 内记录仍为 pending 且 lease_expires_at <= now 时原子转为 unknown；
	// 返回 false 表示条件未命中（可能已被续租、完成或回收），调用方应重新读取状态。
	UpdatePendingAsUnknownIfExpired(ctx context.Context, id int64, scope model.UsageScope, now time.Time) (bool, error)
	// UpdateLease 仅对 scope 内仍为 pending 的行续期 lease_expires_at 并刷新 updated_at；
	// 返回 false 表示该行已被回收或终结，调用方应立即停止上游生成。
	UpdateLease(ctx context.Context, id int64, scope model.UsageScope, expiresAt, updatedAt time.Time) (bool, error)
	// UpdatePendingAsCompleted 仅对 scope 内仍为 pending 的行原子写入 completed、Token 计量与可选重放快照，
	// 同时清空租约；返回 false 表示已不是 pending，调用方不得覆盖既有终态。
	UpdatePendingAsCompleted(ctx context.Context, id int64, scope model.UsageScope, update model.CompletionUpdate) (bool, error)
	// UpdatePendingAsUnknown 仅对 scope 内仍为 pending 的行原子转为 unknown，清零 Token、清空重放快照并释放租约；
	// 返回 false 表示记录已被其他路径终结。
	UpdatePendingAsUnknown(ctx context.Context, id int64, scope model.UsageScope, now time.Time) (bool, error)
	// GetStatus 在 scope 内读取指定记录的 status；不存在返回 ("", false, nil)，数据库错误返回 error。
	GetStatus(ctx context.Context, id int64, scope model.UsageScope) (string, bool, error)
	// UpdateExpiredPendingAsUnknown 批量把所有租约非空且 lease_expires_at <= now 的 pending 行原子转为 unknown，
	// 返回受影响行数；条件更新保证多实例并发安全且不会覆盖 completed。
	UpdateExpiredPendingAsUnknown(ctx context.Context, now time.Time) (int64, error)
}

// UsageQueryStore 是 Usage 统计查询需要的只读仓储操作。
// 聚合按 user_id 查询用户全部 Key 的记录，保证 Key 轮换后历史 Run 用量仍可读。
type UsageQueryStore interface {
	// AggregateRunUsage 在 userID 名下全部 API Key 的记录中按 run_id 分组聚合 runIDs，返回原始列；
	// runIDs 为空时直接返回空结果；Token 仅汇总 completed 行，unknown 单独计数不伪造为零消耗。
	AggregateRunUsage(ctx context.Context, userID string, runIDs []string) ([]model.RunUsageAggregate, error)
}
