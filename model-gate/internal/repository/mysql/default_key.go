// default_key.go 在用户行锁事务中为默认 API Key 提供记录读写。
// 本文件不处理加解密、明文或损坏重签策略；这些业务规则由 service 层独占。
package mysql

import (
	"context"
	"errors"
	"fmt"
	"time"

	"github.com/coustea/ModelGate/internal/model"
	"github.com/coustea/ModelGate/internal/repository"
	"gorm.io/gorm"
	"gorm.io/gorm/clause"
)

// apiKeyTransaction 把仓储操作绑定到同一个数据库事务连接。
type apiKeyTransaction struct {
	db *gorm.DB
}

var _ repository.APIKeyTransaction = (*apiKeyTransaction)(nil)

// DefaultKeyTransaction 在事务中执行默认 Key 回调；事务提交或回滚由回调返回错误决定。
// ctx 同时用于开启事务与回调内查询，取消或超时会使事务回滚；本方法不负责重试。
func (r *APIKeyRepository) DefaultKeyTransaction(ctx context.Context, fn func(repository.APIKeyTransaction) error) error {
	// GORM Transaction 在 fn 返回 nil 时提交，返回非 nil 错误或 panic 时回滚；WithContext 继承请求取消与超时。
	return r.db.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		// 只把事务连接包装后传入回调，所有默认 Key 读写必须走该 tx 才能保持同一事务与行锁。
		return fn(&apiKeyTransaction{db: tx})
	})
}

// LockActiveUser 对当前启用用户行加排他锁，串行化同一用户的并发默认 Key 申请。
// 必须在 DefaultKeyTransaction 回调内调用；用户不存在、已停用或锁等待失败时返回错误。
func (t *apiKeyTransaction) LockActiveUser(ctx context.Context, userID string) error {
	// 在事务内对启用用户行执行 SELECT ... FOR UPDATE；users 表由 Mentorly 维护，这里只读取主键并持锁。
	var owner string
	err := t.db.WithContext(ctx).Table("users").Select("id").
		Where("id = ? AND status = 1", userID).
		// FOR UPDATE 让同一用户的并发默认 Key 事务串行，避免两边同时找不到记录而重复签发。
		// 只有处于 DefaultKeyTransaction 的回调中，该行锁才有效并在提交/回滚时释放。
		Clauses(clause.Locking{Strength: "UPDATE"}).Take(&owner).Error
	if err != nil {
		// 未找到启用用户也会包装成错误，service 据此回滚事务且不签发默认 Key。
		return fmt.Errorf("lock active user: %w", err)
	}
	return nil
}

// FindActiveDefault 读取用户最新的有效加密默认 Key；不存在时返回 (nil, nil)。
// now 由调用方传入以使用统一的 UTC 时钟判断过期；需在持有 LockActiveUser 行锁的事务内调用。
func (t *apiKeyTransaction) FindActiveDefault(ctx context.Context, userID string, now time.Time) (*model.APIKey, error) {
	// 过滤 active 且已有密文的默认 Key：普通 Key 的 encrypted_api_key 为 NULL，密文缺失的坏记录也不会被复用。
	var existing model.APIKey
	err := t.db.WithContext(ctx).
		Where("user_id = ? AND status = ? AND encrypted_api_key IS NOT NULL", userID, model.APIKeyStatusActive).
		// expires_at 为空表示永不过期；非空时必须晚于 now，过期记录不会被选中，service 将走新签发路径。
		Where("expires_at IS NULL OR expires_at > ?", now).
		// 取最新一条；历史上若残留多条有效默认记录，优先复用最近签发的记录。
		Order("id DESC").Take(&existing).Error
	if errors.Is(err, gorm.ErrRecordNotFound) {
		// 未找到不是数据库故障，返回 (nil, nil) 让 service 走签发新 Key 的路径。
		return nil, nil
	}
	if err != nil {
		// 查询失败包装返回，service 会回滚事务并停止签发，避免在锁内状态不明时写入。
		return nil, fmt.Errorf("find active default api key: %w", err)
	}
	// 返回包含 encrypted_api_key 的完整记录，供 service 解密并校验摘要。
	return &existing, nil
}

// Delete 撤销事务范围内的指定 Key 记录。
// 仅条件更新 status，不检查受影响行数；调用方应先在锁内确认记录存在，返回错误时由外层回滚事务。
func (t *apiKeyTransaction) Delete(ctx context.Context, userID string, id int64) error {
	// 与普通 Key 撤销一致只写 status=revoked，不删除物理行，保留审计与历史关联。
	result := t.db.WithContext(ctx).Model(&model.APIKey{}).
		// id 与 user_id 双条件防止撤销其他用户的记录；更新在事务内完成，提交前不对外可见。
		Where("id = ? AND user_id = ?", id, userID).
		Update("status", model.APIKeyStatusRevoked)
	if result.Error != nil {
		// 写失败返回错误，service 会回滚整个默认 Key 事务，避免部分状态提交。
		return fmt.Errorf("delete default api key: %w", result.Error)
	}
	return nil
}

// Create 在事务内写入默认 Key 记录并回填主键，供后续绑定 AAD 密文。
// 这里只持久化传入记录，不生成明文、摘要或密文；失败必须返回错误使事务回滚。
func (t *apiKeyTransaction) Create(ctx context.Context, key *model.APIKey) error {
	// 在事务内插入并由 GORM 回填 key.ID；后续 UpdateEncrypted 依赖该 ID 生成绑定归属的 AAD 密文。
	if err := t.db.WithContext(ctx).Create(key).Error; err != nil {
		// 插入失败返回错误触发事务回滚，不能继续写入密文或提交半成品记录。
		return fmt.Errorf("create default api key: %w", err)
	}
	return nil
}

// UpdateEncrypted 保存默认 Key 密文，只在当前用户和记录范围内更新。
// 不校验密文格式或解密结果，也不检查受影响行数；调用方必须保证在事务内对刚创建并回填 ID 的记录调用。
func (t *apiKeyTransaction) UpdateEncrypted(ctx context.Context, userID string, id int64, encrypted string) error {
	// 在事务内按 id 与 user_id 双条件写入密文字段，防止跨用户篡改；密文由 service 在 Create 拿到 ID 后生成。
	result := t.db.WithContext(ctx).Model(&model.APIKey{}).
		// 范围限定当前用户与记录，避免错误 ID 覆盖其他 Key；事务提交前更新不可见。
		Where("id = ? AND user_id = ?", id, userID).
		Update("encrypted_api_key", encrypted)
	if result.Error != nil {
		// 写密文失败必须返回错误，使已插入的 Key 行随事务回滚，避免留下无密文的默认 Key。
		return fmt.Errorf("store encrypted default api key: %w", result.Error)
	}
	return nil
}
