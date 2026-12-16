// request.go 通过 Context 传递请求 ID，并提供显式的 Zap 日志字段构造。

package logger

import (
	"context"

	"go.uber.org/zap"
)

type requestIDKey struct{}

// WithRequestID 将请求 ID 写入 Context，保留原 Context 的取消信号和截止时间。
func WithRequestID(ctx context.Context, id string) context.Context {
	return context.WithValue(ctx, requestIDKey{}, id)
}

// RequestIDField 从 Context 读取请求 ID 作为 Zap 日志字段；不存在时返回 zap.Skip() 忽略该字段。
func RequestIDField(ctx context.Context) zap.Field {
	if id := RequestID(ctx); id != "" {
		return zap.String("request_id", id)
	}
	return zap.Skip()
}

// RequestID 从 Context 读取请求 ID，不存在时返回空字符串。
func RequestID(ctx context.Context) string {
	if ctx == nil {
		return ""
	}
	id, _ := ctx.Value(requestIDKey{}).(string)
	return id
}
