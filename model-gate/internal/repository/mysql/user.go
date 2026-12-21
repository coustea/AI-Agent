// user.go 提供认证所需的只读用户启用状态查询。
// users 表由 Mentorly 维护，ModelGate 只读取存在性与启用状态，不承担用户写操作。
package mysql

import (
	"context"

	"gorm.io/gorm"
)

// ActiveUser 返回按用户 ID 查询启用状态的函数，供 AuthService 验签后确认账号可用。
// 数据库错误原样返回，由认证流程作为内部错误处理。
// db 必须已连接；返回的闭包不缓存结果，每次调用都按传入 ctx 查询实时 status。
func ActiveUser(db *gorm.DB) func(context.Context, string) (bool, error) {
	// 闭包保留 db 引用但不预先查询，每次 JWT 验签按当前 status 判断，账号停用立即生效。
	return func(ctx context.Context, id string) (bool, error) {
		var count int64
		// users 表由 Mentorly 维护，这里只做只读 id + status=1 计数；WithContext 传播请求超时与取消。
		err := db.WithContext(ctx).Table("users").Where("id = ? AND status = 1", id).Count(&count).Error
		// 查询失败时 count 可能为 0，但调用方必须优先处理 err，不能把数据库故障当作账号停用。
		return count > 0, err
	}
}
