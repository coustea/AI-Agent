// usage.go 实现 MySQL Usage 仓储：集中处理所有 GORM 条件更新、唯一键冲突、
// 租约回收和 Run 聚合 SQL，业务层只调用仓储接口并处理业务语义。
package mysql

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"time"

	"github.com/coustea/ModelGate/internal/model"
	"github.com/coustea/ModelGate/internal/repository"
	"gorm.io/gorm"
)

// UsageRepository 使用 GORM 读写 usage_records 表。
type UsageRepository struct {
	db *gorm.DB
}

// 编译期确认仓储实现满足生命周期与查询两类接口。
var (
	_ repository.UsageStore      = (*UsageRepository)(nil)
	_ repository.UsageQueryStore = (*UsageRepository)(nil)
)

// NewUsageRepository 创建 Usage 仓储。
func NewUsageRepository(db *gorm.DB) *UsageRepository {
	// 只保存共享连接引用；每次操作通过 WithContext 派生请求上下文，不持有事务或连接所有权。
	return &UsageRepository{db: db}
}

// CreatePending 插入 pending 记录并回填主键；携带 Call-ID 时唯一键冲突返回 (false, nil)，
// 由业务层重新读取既有记录做幂等判定。其它数据库错误必须原样暴露以便失败关闭。
func (r *UsageRepository) CreatePending(ctx context.Context, record *model.UsageRecord) (bool, error) {
	// 使用请求上下文插入；成功后 GORM 回填自增 ID，供调用方创建租约句柄与后续条件更新。
	err := r.db.WithContext(ctx).Create(record).Error
	if err == nil {
		// 插入成功即占据唯一键（若带 Call-ID），返回 true 让调用方开始租约心跳并调用上游。
		return true, nil
	}
	// 只有携带非空 Call-ID 时唯一键冲突才是可重读的幂等信号；call_id 为 NULL 不参与唯一约束。
	if record.CallID != nil && errors.Is(err, gorm.ErrDuplicatedKey) {
		// gorm.ErrDuplicatedKey 依赖连接开启 TranslateError；返回 (false, nil) 提示业务层重读既有记录。
		return false, nil
	}
	// 其它错误（含连接/事务故障）无法证明记录是否已落库，必须包装暴露让调用方失败关闭。
	return false, fmt.Errorf("register pending call: %w", err)
}

// FindCall 按用户、API Key 与 Call-ID 读取单条记录；不存在时返回 (nil, nil)。
// scope 必须与创建时一致；数据库错误原样返回。
func (r *UsageRepository) FindCall(ctx context.Context, scope model.UsageScope, callID string) (*model.UsageRecord, error) {
	// 唯一约束是 (api_key_id, call_id)，查询必须同时限定 user_id 与 api_key_id，避免跨 Key 误命中。
	var record model.UsageRecord
	err := r.db.WithContext(ctx).
		// 三个条件均来自已认证身份与请求头，不能只按 call_id 查询。
		Where("user_id = ? AND api_key_id = ? AND call_id = ?",
			scope.UserID, scope.APIKeyID, callID).
		// 取首条记录；唯一键保证最多命中一行，同时读回 replay_json 等全部列供重放。
		First(&record).Error
	if errors.Is(err, gorm.ErrRecordNotFound) {
		// 记录不存在属于可预期结果，返回 (nil, nil) 让 metering 与存储故障区分处理。
		return nil, nil
	}
	if err != nil {
		// 数据库错误原样返回，调用方会终止请求而不是误认为记录不存在可重新转发。
		return nil, err
	}
	// 返回完整记录供幂等冲突判定与响应重放。
	return &record, nil
}

// UpdatePendingAsUnknownIfExpired 仅当记录仍为 pending 且租约已过期时原子转为 unknown。
// 返回 false 表示条件未命中（可能已被其它实例续租或终结），业务层应重新读取状态；数据库错误返回 error。
func (r *UsageRepository) UpdatePendingAsUnknownIfExpired(ctx context.Context, id int64, scope model.UsageScope, now time.Time) (bool, error) {
	// 单条条件 UPDATE 把范围、pending 状态与租约过期三个校验合并为原子操作，避免先查后改的竞态。
	result := r.db.WithContext(ctx).
		Model(&model.UsageRecord{}).
		// lease_expires_at <= now 对 NULL 不成立，未持有租约的行不会被误回收；已续租或已终结的行也不会命中。
		Where("id = ? AND user_id = ? AND api_key_id = ? AND status = ? AND lease_expires_at <= ?",
			id, scope.UserID, scope.APIKeyID, model.UsageStatusPending, now).
		// 复用统一 unknown 更新定义，确保 Token 清零、usage_source=unknown、重放清空并释放租约。
		Updates(unknownUsageUpdates(now))
	if result.Error != nil {
		// 条件更新失败属于存储不确定，直接返回错误让调用方停止后续判断。
		return false, result.Error
	}
	// 仅当仍为过期 pending 时 RowsAffected>0；0 表示刚被续租、完成或回收，调用方应重读状态。
	return result.RowsAffected > 0, nil
}

// UpdateLease 仅对仍属于本调用范围的 pending 行续期租约；返回 false 表示该行已被回收或终结。
// expiresAt 为新租约截止时间，updatedAt 为本次心跳时间；数据库错误返回 error。
func (r *UsageRepository) UpdateLease(ctx context.Context, id int64, scope model.UsageScope, expiresAt, updatedAt time.Time) (bool, error) {
	// 只更新 scope 内仍为 pending 的行；回收程序或其它实例若已置终态，条件不命中，避免复活终态。
	result := r.db.WithContext(ctx).
		Model(&model.UsageRecord{}).
		// 状态与范围条件与终态更新保持一致，保证只有当前活跃调用能续约自己的租约。
		Where("id = ? AND user_id = ? AND api_key_id = ? AND status = ?",
			id, scope.UserID, scope.APIKeyID, model.UsageStatusPending).
		// 同时刷新 lease_expires_at 与 updated_at；后者用于排查最近一次心跳时刻。
		Updates(map[string]any{"lease_expires_at": expiresAt, "updated_at": updatedAt})
	if result.Error != nil {
		// 续租失败返回错误，心跳协程记录日志并按已确认的截止时间判断是否取消上游生成。
		return false, result.Error
	}
	// false 表示该行已不是本调用的 pending，调用方应立即取消上游请求。
	return result.RowsAffected > 0, nil
}

// UpdatePendingAsCompleted 原子地把 pending 行转为 completed，并写入计量字段与可选重放快照。
// 返回 false 表示该行已不再是 pending，业务层不得覆盖既有终态；数据库或重放序列化错误返回 error。
func (r *UsageRepository) UpdatePendingAsCompleted(ctx context.Context, id int64, scope model.UsageScope, update model.CompletionUpdate) (bool, error) {
	// 构造一次条件 UPDATE 的全部列：状态、计量、重放与租约清理在同一语句生效，
	// 默认清空 replay_json/lease_expires_at，updated_at 使用调用方传入的统一时钟。
	updates := map[string]any{
		"status":           model.UsageStatusCompleted,
		"usage_source":     update.UsageSource,
		"input_tokens":     update.InputTokens,
		"output_tokens":    update.OutputTokens,
		"total_tokens":     update.TotalTokens,
		"cached_tokens":    update.CachedTokens,
		"reasoning_tokens": update.ReasoningTokens,
		"replay_json":      nil,
		"lease_expires_at": nil,
		"updated_at":       update.UpdatedAt,
	}
	// replay_json 只保存满足重放条件的响应快照；普通调用直接写 NULL，
	// 避免把响应元数据散落在多个可空列里。
	if update.Replay != nil {
		// 在数据库写入前完成 JSON 编码；序列化失败直接返回，不执行部分 UPDATE。
		encoded, err := json.Marshal(update.Replay)
		if err != nil {
			return false, fmt.Errorf("encode replay response: %w", err)
		}
		// longtext 列写入 JSON 字符串，供后续 Call-ID 请求反序列化重放。
		updates["replay_json"] = string(encoded)
	}

	// 以 status=pending 作为乐观锁条件：只有尚未被回收或终结的行能被完成，冲突时绝不覆盖既有终态。
	result := r.db.WithContext(ctx).
		Model(&model.UsageRecord{}).
		Where("id = ? AND user_id = ? AND api_key_id = ? AND status = ?",
			id, scope.UserID, scope.APIKeyID, model.UsageStatusPending).
		Updates(updates)
	if result.Error != nil {
		// 数据库错误返回给 CompleteCall；心跳停止后由 CallSettlement.Complete 记录日志并立即尽力 MarkUnknown 写 unknown，
		// 只有该兜底也失败时才等待租约过期由恢复程序回收。
		return false, result.Error
	}
	// 命中 pending 行才表示完成持久化；false 时业务层不得把未写入的终态当作成功。
	return result.RowsAffected > 0, nil
}

// UpdatePendingAsUnknown 原子地把 pending 行转为 unknown 终态；unknown 会清空 Token 与重放快照。
// now 写入 updated_at；数据库错误返回 error。
func (r *UsageRepository) UpdatePendingAsUnknown(ctx context.Context, id int64, scope model.UsageScope, now time.Time) (bool, error) {
	// 仅命中 scope 内仍为 pending 的行，防止覆盖已被其它路径写入的 completed 计量。
	result := r.db.WithContext(ctx).
		Model(&model.UsageRecord{}).
		// 条件与 completed 更新一致，范围不符或已终结的行保持原状。
		Where("id = ? AND user_id = ? AND api_key_id = ? AND status = ?",
			id, scope.UserID, scope.APIKeyID, model.UsageStatusPending).
		// 复用统一 unknown 定义，保证 Token 清零与 usage_source=unknown 完全一致。
		Updates(unknownUsageUpdates(now))
	if result.Error != nil {
		// 更新失败返回错误，由调用方记录并依赖后台恢复流程兜底。
		return false, result.Error
	}
	// 返回是否实际转换了 pending 行；false 表示该行已被其它路径终结。
	return result.RowsAffected > 0, nil
}

// GetStatus 读取指定调用范围内记录的状态；不存在时返回 ("", false, nil)。
// 数据库错误返回 error。
func (r *UsageRepository) GetStatus(ctx context.Context, id int64, scope model.UsageScope) (string, bool, error) {
	// 只查询 status 一列以减少扫描；条件同时限定 id、user_id 与 api_key_id，避免跨范围读取状态。
	var record model.UsageRecord
	err := r.db.WithContext(ctx).Select("status").
		Where("id = ? AND user_id = ? AND api_key_id = ?",
			id, scope.UserID, scope.APIKeyID).
		// 读取单行；不存在由 ErrRecordNotFound 分支转换为 found=false。
		First(&record).Error
	if errors.Is(err, gorm.ErrRecordNotFound) {
		// 不存在返回空状态与 found=false，调用方据业务语义决定重试或冲突处理。
		return "", false, nil
	}
	if err != nil {
		// 查询故障返回错误，调用方不能把错误误判为记录不存在。
		return "", false, err
	}
	// found=true 时 status 为当前持久化的 pending/completed/unknown 值。
	return record.Status, true, nil
}

// UpdateExpiredPendingAsUnknown 把所有租约已过期的 pending 行原子转为 unknown。
// 条件 UPDATE 保证多实例并发安全，也不会覆盖已完成的调用；now 为统一 UTC 判定时刻。
func (r *UsageRepository) UpdateExpiredPendingAsUnknown(ctx context.Context, now time.Time) (int64, error) {
	// 条件限制为 pending 且租约非空、已到期；lease_expires_at IS NULL 的异常行不在此回收范围。
	result := r.db.WithContext(ctx).
		Model(&model.UsageRecord{}).
		Where("status = ? AND lease_expires_at IS NOT NULL AND lease_expires_at <= ?",
			model.UsageStatusPending, now).
		// 复用统一 unknown 更新，确保过期回收与主动标记终态语义一致。
		Updates(unknownUsageUpdates(now))
	if result.Error != nil {
		// 回收失败包装返回：启动调用方据此中止进程，后台 RunRecovery 循环则记录错误并等待下一轮重试。
		return 0, fmt.Errorf("recover expired pending calls: %w", result.Error)
	}
	// 返回本次实际转换的行数，仅用于日志观察；多实例并发时可能为 0。
	return result.RowsAffected, nil
}

// AggregateRunUsage 按用户范围分组聚合多个 Run，包含该用户全部 API Key 的调用记录。
// 状态计数与 Token 汇总分开：unknown 调用计入终态调用数，但不伪造 Token。
// runIDs 为空直接返回空结果；数据库错误返回 error。
func (r *UsageRepository) AggregateRunUsage(ctx context.Context, userID string, runIDs []string) ([]model.RunUsageAggregate, error) {
	// 空输入直接返回 nil，避免构造非法的 IN () 或发起无意义查询。
	if len(runIDs) == 0 {
		return nil, nil
	}
	// 结果按 Run 逐行扫描；input/output/total 使用 *int64，保留无 completed 行时的 SQL NULL 语义。
	var rows []model.RunUsageAggregate
	err := r.db.WithContext(ctx).
		Model(&model.UsageRecord{}).
		// 复用唯一聚合 SQL 片段，列名必须与 RunUsageAggregate 的 gorm column 标签一致。
		Select("run_id, "+runUsageSelect).
		// 按 user_id 过滤覆盖该用户全部 API Key，Key 轮换后历史 Run 用量仍可读取。
		Where("user_id = ?", userID).
		// 指定 Run 批量过滤，由数据库展开 IN 参数并一次返回多个 Run 的聚合。
		Where("run_id IN ?", runIDs).
		// 每个 Run 归并为一行，避免调用方自行分组。
		Group("run_id").
		// 扫描到原始聚合结构，service 再转换为公开 RunUsage；无匹配 Run 时结果少于输入数量。
		Scan(&rows).Error
	if err != nil {
		// 查询错误原样返回；不能返回零值结果伪装成没有调用或零消耗。
		return nil, err
	}
	// 返回按 run_id 聚合的原始行，仅包含命中的 Run。
	return rows, nil
}

// runUsageSelect 是 Run 聚合 SQL 的唯一实现，保持在仓储层避免业务层拼列名。
// Token 的 input/output/total 求和刻意不加 COALESCE，无 completed 行时保持 NULL 表示未知而非 0；
// 计数与 cached/reasoning 使用 COALESCE 归零；status 与 usage_source 常量值在 SQL 中硬编码，必须与 model 保持一致。
const runUsageSelect = `COALESCE(SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END), 0) AS completed_calls,
	COALESCE(SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END), 0) AS pending_calls,
	COALESCE(SUM(CASE WHEN status = 'unknown' THEN 1 ELSE 0 END), 0) AS unknown_calls,
	SUM(CASE WHEN status = 'completed' THEN input_tokens END) AS input_tokens,
	SUM(CASE WHEN status = 'completed' THEN output_tokens END) AS output_tokens,
	SUM(CASE WHEN status = 'completed' THEN total_tokens END) AS total_tokens,
	COALESCE(SUM(CASE WHEN status = 'completed' THEN cached_tokens ELSE 0 END), 0) AS cached_tokens,
	COALESCE(SUM(CASE WHEN status = 'completed' THEN reasoning_tokens ELSE 0 END), 0) AS reasoning_tokens,
	COALESCE(SUM(CASE WHEN status = 'completed' AND usage_source = 'provider' THEN 1 ELSE 0 END), 0) AS provider_calls,
	COALESCE(SUM(CASE WHEN status = 'completed' AND usage_source = 'estimated' THEN 1 ELSE 0 END), 0) AS estimated_calls`

// unknownUsageUpdates 是 unknown 终态的唯一更新定义：Token 清零、清空重放快照并释放租约。
// 由主动标记、过期回收与冲突过期分支共用，返回 GORM Updates 所需的列映射；now 写入 updated_at。
func unknownUsageUpdates(now time.Time) map[string]any {
	return map[string]any{
		"status":       model.UsageStatusUnknown,
		"usage_source": model.UsageSourceUnknown,
		// Token 全部归零：unknown 不伪造消耗，真实语义由 usage_source=unknown 表达。
		"input_tokens":     0,
		"output_tokens":    0,
		"total_tokens":     0,
		"cached_tokens":    0,
		"reasoning_tokens": 0,
		// 无可用用量就不保留可重放快照；释放租约后回收条件 SQL 不会再次命中该行。
		"replay_json":      nil,
		"lease_expires_at": nil,
		"updated_at":       now,
	}
}
