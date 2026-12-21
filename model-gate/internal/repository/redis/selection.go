// selection.go 使用 Redis 保存每个用户的当前回答模型，未选择时返回空串由服务回退默认模型。
package redis

import (
	"context"
	"errors"
	"fmt"

	"github.com/coustea/ModelGate/internal/repository"
	goredis "github.com/redis/go-redis/v9"
)

const modelSelectionKeyPrefix = "model:selection:"

// ModelSelectionRepository 是当前模型选择的 Redis 实现。
type ModelSelectionRepository struct {
	client *goredis.Client
}

var _ repository.ModelSelectionStore = (*ModelSelectionRepository)(nil)

// NewModelSelectionRepository 校验 Redis 客户端后创建选择仓储。
// client 必须非空，生命周期由调用方管理；为 nil 时返回错误。
func NewModelSelectionRepository(client *goredis.Client) (*ModelSelectionRepository, error) {
	if client == nil {
		// nil 客户端会让 Get/Update 触发空指针，必须在构造阶段拒绝。
		return nil, errors.New("redis client is required")
	}
	// 只保存共享客户端引用，键前缀与无 TTL 存储策略封装在本仓储内。
	return &ModelSelectionRepository{client: client}, nil
}

// Get 读取用户当前模型；键不存在不是错误，返回空串。
// Redis 访问失败返回包装后的 error。
func (r *ModelSelectionRepository) Get(ctx context.Context, userID string) (string, error) {
	// 固定前缀加 user_id 构成每用户独立的 Key，避免跨用户共享当前模型。
	value, err := r.client.Get(ctx, modelSelectionKeyPrefix+userID).Result()
	if errors.Is(err, goredis.Nil) {
		// 键不存在代表用户从未选择模型，不是故障；返回空串让 service 回退默认模型。
		return "", nil
	}
	if err != nil {
		// 网络、认证或超时错误包装返回，service 将其映射为模型选择不可用。
		return "", fmt.Errorf("read model selection: %w", err)
	}
	// 返回持久化的模型 ID 原文；是否仍在目录中由 service 解析时校验并在失效时回退默认。
	return value, nil
}

// Update 保存用户当前模型，后续新运行读取此值。
// 使用无 TTL 的覆盖 SET，无 CAS 或版本控制；并发更新以最后一次成功写入为准。
func (r *ModelSelectionRepository) Update(ctx context.Context, userID string, model string) error {
	// TTL 设为 0 表示键永不过期，选择持续保存直到被新值覆盖或 Redis 数据被清理。
	if err := r.client.Set(ctx, modelSelectionKeyPrefix+userID, model, 0).Err(); err != nil {
		// 写入失败保留原因返回，service 会映射为选择不可用且不声称更新成功。
		return fmt.Errorf("save model selection: %w", err)
	}
	return nil
}
