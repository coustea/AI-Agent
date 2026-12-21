// selection.go 定义按用户保存当前回答模型的持久化边界，选择结果由 ModelGate 独占。
package repository

import "context"

// ModelSelectionStore 读写用户在模型目录中的当前选择。
type ModelSelectionStore interface {
	// Get 读取用户保存的当前模型 ID；键不存在返回 ("", nil)，由 service 回退默认模型；存储故障返回 error。
	Get(ctx context.Context, userID string) (string, error)
	// Update 覆盖保存用户当前模型 ID；调用方应传入已通过目录校验的模型，写入失败返回 error。
	Update(ctx context.Context, userID string, model string) error
}
