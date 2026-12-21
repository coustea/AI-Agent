// api_key.go 定义 API Key 仓储接口与默认 Key 事务内的数据访问契约。
// 接口只接收/返回数据模型；默认 Key 的加解密、明文与重签策略留在 service 层。
package repository

import (
	"context"
	"time"

	"github.com/coustea/ModelGate/internal/model"
)

// APIKeyTransaction 是默认 Key 事务内可执行的仓储操作集合。
// 实现必须把所有操作绑定到同一个数据库事务，事务提交与回滚由 DefaultKeyTransaction 的
// 回调结果控制，调用方不得绕过事务单独使用这些方法。
type APIKeyTransaction interface {
	// LockActiveUser 锁定当前启用用户行，确保同一用户的并发申请串行执行。
	// 必须在事务回调开头调用；用户不存在、已停用或数据库失败时返回错误，调用方不得继续签发。
	LockActiveUser(ctx context.Context, userID string) error
	// FindActiveDefault 读取用户有效的加密默认 Key；不存在时返回 (nil, nil)。
	// 有效指 status=active、encrypted_api_key 非空且未过期（expires_at 为空或晚于 now）；
	// 依赖调用方先持有 LockActiveUser 的行锁，避免并发事务重复签发。
	FindActiveDefault(ctx context.Context, userID string, now time.Time) (*model.APIKey, error)
	// Delete 在事务内撤销指定用户的 Key。
	// 仅按 id 与 user_id 条件更新状态，不物理删除；这里用于撤销无法解密或摘要不匹配的默认 Key。
	Delete(ctx context.Context, userID string, id int64) error
	// Create 写入新 Key 记录并回填主键。
	// 事务内后续 UpdateEncrypted 依赖回填的 ID 绑定 AAD 密文；失败应返回错误触发回滚。
	Create(ctx context.Context, key *model.APIKey) error
	// UpdateEncrypted 保存默认 Key 密文。
	// 密文由 service 生成并绑定 userID 与记录 ID；只能在事务内 Create 之后调用，失败须回滚新记录。
	UpdateEncrypted(ctx context.Context, userID string, id int64, encrypted string) error
}

// APIKeyRepository 是 API Key 业务依赖的数据访问契约。
// 未找到记录时 Get/FindActiveByHash 返回 (nil, nil)，不向业务层泄露 GORM 错误；
// Delete 返回记录是否存在，重复撤销仍视为成功。
type APIKeyRepository interface {
	// Create 插入一条 API Key 记录并回填主键；唯一键冲突或数据库错误包装后返回。
	Create(ctx context.Context, key *model.APIKey) error
	// List 返回指定用户全部 API Key 元数据（含已撤销记录），按 ID 倒序且不包含密文字段。
	List(ctx context.Context, userID string) ([]model.APIKey, error)
	// Get 按用户范围与 ID 查询单条元数据；不存在或属于其他用户时返回 (nil, nil)，数据库错误返回 error。
	Get(ctx context.Context, userID string, id int64) (*model.APIKey, error)
	// DefaultKeyTransaction 开启数据库事务并把绑定事务的 APIKeyTransaction 传给 fn；
	// fn 返回非 nil 时回滚，返回 nil 时提交，事务内串行化依赖 LockActiveUser。
	DefaultKeyTransaction(ctx context.Context, fn func(APIKeyTransaction) error) error
	// Update 只更新指定用户范围内 Key 的 name；返回 false 表示记录不存在，不负责名称合法性校验。
	Update(ctx context.Context, userID string, id int64, name string) (bool, error)
	// Delete 将指定用户范围内 Key 标记为 revoked；返回 false 表示记录不存在，重复撤销保持幂等。
	Delete(ctx context.Context, userID string, id int64) (bool, error)
	// FindActiveByHash 按摘要查询 active 且所属用户启用的 Key；不存在返回 (nil, nil)，
	// 不检查 ExpiresAt，过期判定留给 service，数据库错误返回 error。
	FindActiveByHash(ctx context.Context, hash string) (*model.APIKey, error)
}
