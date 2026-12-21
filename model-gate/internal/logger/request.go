// request.go 通过 Context 传递请求 ID，并提供显式的 Zap 日志字段构造。
// 读取函数对 nil Context 与缺失值返回空结果；日志字段构造在缺失或空 ID 时返回 zap.Skip()。

package logger

import (
	"context"

	"go.uber.org/zap"
)

// requestIDKey 是包内私有的 Context 键类型，避免与其他包的键冲突或被外部伪造。
type requestIDKey struct{}

// WithRequestID 将请求 ID 写入 Context，保留原 Context 的取消信号和截止时间。
// 与标准库 context.WithValue 一致，传入 nil Context 会 panic；空 id 可写入但会被日志字段构造跳过。
func WithRequestID(ctx context.Context, id string) context.Context {
	// 使用私有键类型保存值，避免调用方覆盖其他中间件写入的上下文数据。
	return context.WithValue(ctx, requestIDKey{}, id)
}

// RequestIDField 从 Context 读取请求 ID 作为 Zap 日志字段；不存在时返回 zap.Skip() 忽略该字段。
// 字段名固定为 request_id；ID 为空字符串时同样返回 zap.Skip()，避免输出空值字段。
func RequestIDField(ctx context.Context) zap.Field {
	if id := RequestID(ctx); id != "" {
		// 只在存在非空 ID 时输出字段，保持无请求上下文场景的日志结构稳定。
		return zap.String("request_id", id)
	}
	return zap.Skip()
}

// RequestID 从 Context 读取请求 ID，不存在时返回空字符串。
// ctx 为 nil 时安全返回空字符串；存储值类型不符或未写入时同样返回空字符串。
func RequestID(ctx context.Context) string {
	if ctx == nil {
		// 允许调用方传入未初始化的 Context，避免日志辅助函数自身触发空指针崩溃。
		return ""
	}
	// 类型断言使用双返回值形式，键缺失或值非字符串时安全退化为空字符串。
	id, _ := ctx.Value(requestIDKey{}).(string)
	return id
}
