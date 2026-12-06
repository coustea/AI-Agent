// request.go 通过请求 Context 保存和获取带请求 ID 的日志器，串联一次请求中的各阶段日志。

package logger

import (
	"context"

	"go.uber.org/zap"
)

type requestLoggerKey struct{}

// WithRequestID 返回附带请求日志器的新 Context，保留原 Context 的取消信号和截止时间。
func WithRequestID(ctx context.Context, id string) context.Context {
	// 将附带 request_id 的子日志器存入请求 Context，后续链路无需重复添加该字段。
	// 使用包内专用类型作为键，避免与其他组件存入 Context 的值发生冲突。
	return context.WithValue(ctx, requestLoggerKey{}, zap.L().With(zap.String("request_id", id)))
}

// FromContext 获取当前请求的日志器；未设置时返回全局日志器。
func FromContext(ctx context.Context) *zap.Logger {
	// 优先复用当前请求的子日志器，使转发、异常处理和访问日志关联到同一个请求。
	if logger, ok := ctx.Value(requestLoggerKey{}).(*zap.Logger); ok {
		return logger
	}
	// 没有请求日志器的调用仍可使用全局日志器，不强制依赖 HTTP 中间件。
	return zap.L()
}
