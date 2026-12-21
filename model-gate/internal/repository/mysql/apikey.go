// apikey.go 实现 MySQL API Key 仓储，集中处理用户范围过滤与记录不存在语义。
package mysql

import (
	"context"
	"errors"
	"fmt"

	"github.com/coustea/ModelGate/internal/model"
	"github.com/coustea/ModelGate/internal/repository"
	"gorm.io/gorm"
)

// APIKeyRepository 使用 GORM 读写 api_keys 表。
type APIKeyRepository struct {
	db *gorm.DB
}

// apiKeyColumns 显式列出 ModelGate 需要读取的列，排除默认凭据列 encrypted_api_key；
// 普通查询与鉴权只读取元数据，密文仅用于默认凭据的复用判断。
var apiKeyColumns = []string{
	"id", "user_id", "name", "key_prefix", "key_hash", "status", "expires_at", "created_at",
}

// 编译期确认仓储实现满足业务层依赖的接口。
var _ repository.APIKeyRepository = (*APIKeyRepository)(nil)

// NewAPIKeyRepository 创建 API Key 仓储。
// db 必须已由调用方初始化，本仓储不接管连接池生命周期。
func NewAPIKeyRepository(db *gorm.DB) *APIKeyRepository {
	// 仅保存共享连接引用；查询时通过 WithContext 继承请求取消与超时，不在这里预开事务或连接。
	return &APIKeyRepository{db: db}
}

// Create 写入新 API Key 记录，GORM 自动回填主键 ID。
func (r *APIKeyRepository) Create(ctx context.Context, key *model.APIKey) error {
	// 使用请求上下文写入，取消或超时能中止数据库操作并交由连接池回收；成功后 GORM 回填 key.ID。
	if err := r.db.WithContext(ctx).Create(key).Error; err != nil {
		// 包装底层错误以保留唯一键冲突与连接故障原因，供上层日志与错误映射使用。
		return fmt.Errorf("create api key: %w", err)
	}
	return nil
}

// List 按用户范围读取全部记录，按 ID 倒序返回。
func (r *APIKeyRepository) List(ctx context.Context, userID string) ([]model.APIKey, error) {
	// 查询结果可能为空，仍返回切片供业务层直接遍历；按用户隔离且排除密文列。
	var keys []model.APIKey
	err := r.db.WithContext(ctx).
		// 只读取元数据列，避免默认 Key 的 encrypted_api_key 随列表进入响应或内存。
		Select(apiKeyColumns).
		// 强制限定 user_id，防止跨用户枚举 Key。
		Where("user_id = ?", userID).
		// 新记录在前，保持管理列表稳定顺序。
		Order("id DESC").
		Find(&keys).Error
	if err != nil {
		// 查询失败必须返回错误，不能把数据库故障伪装成空列表。
		return nil, fmt.Errorf("list api keys: %w", err)
	}
	// 返回完整元数据切片，不包含加密默认凭据。
	return keys, nil
}

// Get 按用户与 ID 读取单条记录；不存在时返回 (nil, nil)。
func (r *APIKeyRepository) Get(ctx context.Context, userID string, id int64) (*model.APIKey, error) {
	// 按 id 与 user_id 双条件读取，范围外记录等同不存在，避免泄露其他用户 Key。
	var key model.APIKey
	err := r.db.WithContext(ctx).
		// 详情不需要密文，统一使用元数据列集合。
		Select(apiKeyColumns).
		// 两列同时匹配是用户归属校验的关键，不能只按 id 查询。
		Where("id = ? AND user_id = ?", id, userID).
		First(&key).Error
	if errors.Is(err, gorm.ErrRecordNotFound) {
		// GORM 的未找到哨兵转换为 (nil, nil)，不向业务层泄露 ORM 错误。
		return nil, nil
	}
	if err != nil {
		// 非“未找到”错误保留原因返回，避免把连接或 SQL 故障误判为记录不存在。
		return nil, fmt.Errorf("get api key: %w", err)
	}
	// 仅确认存在时返回指针，调用方可用 nil 判断范围外或不存在。
	return &key, nil
}

// Delete 将范围内记录置为 revoked；已撤销时保持幂等。
// 返回记录是否存在，不存在时由业务层映射为 ErrAPIKeyNotFound。
func (r *APIKeyRepository) Delete(ctx context.Context, userID string, id int64) (bool, error) {
	// 仅将 status 置为 revoked，不物理删除，保留历史记录与引用；重复撤销由 updateField 兜底为幂等成功。
	return r.updateField(ctx, userID, id, "status", model.APIKeyStatusRevoked)
}

// Update 只更新指定用户的 Key 名称。
func (r *APIKeyRepository) Update(ctx context.Context, userID string, id int64, name string) (bool, error) {
	// 只允许改名称，用户范围与记录存在性由 updateField 校验；返回 false 交给 service 映射 ErrAPIKeyNotFound。
	return r.updateField(ctx, userID, id, "name", name)
}

// updateField 在同一用户范围内更新指定列，并区分未变更与记录不存在。
func (r *APIKeyRepository) updateField(ctx context.Context, userID string, id int64, column string, value any) (bool, error) {
	// 查询先限定 id 与 user_id，生成 UPDATE 时复用同一条件，确保无法修改其他用户的 Key。
	query := r.db.WithContext(ctx).Model(&model.APIKey{}).Where("id = ? AND user_id = ?", id, userID)
	// 执行单列更新；GORM 把实际受影响行数放入 result.RowsAffected。
	result := query.Update(column, value)
	if result.Error != nil {
		// 数据库错误必须原样包装返回，不能继续走存在性判断而把故障误报为不存在。
		return false, fmt.Errorf("update api key: %w", result.Error)
	}
	if result.RowsAffected > 0 {
		// 有行被更新说明记录存在且归属匹配，直接返回成功。
		return true, nil
	}

	var count int64
	// MySQL 驱动默认未启用 CLIENT_FOUND_ROWS，写入值未变化时会报告 RowsAffected=0（如重复撤销、名称不变），
	// 因此必须按同一范围再计数，才能区分“记录存在但无需变更”与“记录不存在”。
	if err := query.Count(&count).Error; err != nil {
		// 计数失败同样返回错误，避免把不确定状态误报为记录不存在。
		return false, fmt.Errorf("check api key ownership: %w", err)
	}
	// count>0 表示记录存在（即使更新未改变值），否则由业务层映射为未找到。
	return count > 0, nil
}

// FindActiveByHash 按摘要读取仍为 active 且所属 users 账号启用的记录；不存在时返回 (nil, nil)。
// 过期判断由 service 负责，避免仓储混入业务规则。
func (r *APIKeyRepository) FindActiveByHash(ctx context.Context, hash string) (*model.APIKey, error) {
	// 按摘要定位唯一 Key，只返回仍为 active 且所属用户启用的记录；过期判断不在这里做。
	var key model.APIKey
	err := r.db.WithContext(ctx).
		// 鉴权路径只需要元数据，绝不读取 encrypted_api_key 列。
		Select(apiKeyColumns).
		// 摘要必须唯一且状态为 active；已撤销记录不可通过鉴权。
		Where("key_hash = ? AND status = ?", hash, model.APIKeyStatusActive).
		// 额外校验 users 表中的启用状态：账号停用后其未过期 Key 也不能继续调用。
		// users 表由 Mentorly 维护，这里只做只读 EXISTS 子查询，不改表结构或数据。
		Where("EXISTS (SELECT 1 FROM users WHERE users.id = api_keys.user_id AND users.status = 1)").
		First(&key).Error
	if errors.Is(err, gorm.ErrRecordNotFound) {
		// 未找到映射为 (nil, nil)，由 service 统一转换为 ErrInvalidAPIKey。
		return nil, nil
	}
	if err != nil {
		// 查询故障保留原因返回，认证中间件会记录日志并返回 500，不会误判为凭据无效的 401。
		return nil, fmt.Errorf("query api key: %w", err)
	}
	// 返回元数据记录供 service 校验过期时间并封装 Identity。
	return &key, nil
}
