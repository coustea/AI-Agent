// usage.go 定义 Usage 契约与记录器公共辅助。
// 调用生命周期（Pending、幂等、租约、终态）在 call.go，过期回收在 recovery.go；
// 所有持久化通过注入的 repository.UsageStore 完成，本文件不持有 GORM 连接或写 SQL。
package metering

import (
	"context"
	"errors"
	"time"

	"github.com/coustea/ModelGate/internal/logger"
	"github.com/coustea/ModelGate/internal/model"
	"github.com/coustea/ModelGate/internal/repository"
	"go.uber.org/zap"
)

const (
	// 仓储写操作默认超时，防止数据库故障无限阻塞请求或终态结算。
	defaultUsageWriteTimeout = 5 * time.Second
	// pending 调用在未显式配置时使用的默认租期。
	defaultLeaseDuration = 30 * time.Second
	// 后台回收默认最大扫描间隔，避免配置租期过长时回收过慢。
	defaultRecoveryInterval = 10 * time.Second
	defaultMaxReplayBody    = 1 << 20 // 1 MiB：限制 MySQL 中保存的模型响应正文副本大小。
)

// UsageRecorder 拥有调用生命周期状态转换与租约心跳。
// 写操作使用脱离客户端取消信号的有界上下文，确保调用方断开后已完成的模型调用仍能记录；
// 仓储注入使计量领域逻辑可以脱离具体数据库测试与替换。
type UsageRecorder struct {
	store         repository.UsageStore
	WriteTimeout  time.Duration
	LeaseDuration time.Duration
	MaxReplayBody int
	Log           *zap.Logger
}

// NewUsageRecorder 校验仓储依赖并创建调用计量记录器。
// store 为空即失败；WriteTimeout/LeaseDuration/MaxReplayBody 未配置或非正值时由运行时回退默认值；
// baseLog 为空时经 logger.Default 回退静默日志器，避免心跳错误日志空指针。
func NewUsageRecorder(store repository.UsageStore, writeTimeout time.Duration, baseLog *zap.Logger) (*UsageRecorder, error) {
	if store == nil {
		// 仓储是唯一持久化边界，缺失即无法保证计量，构造阶段直接失败而不是运行时解引用。
		return nil, errors.New("usage repository is required")
	}
	return &UsageRecorder{
		store:        store,
		WriteTimeout: writeTimeout,
		// logger.Default 保证返回非空日志器，nil 入参不会让后续续租错误日志崩溃。
		Log: logger.Default(baseLog),
	}, nil
}

// UsageResult 是调用完成时写入的归一化、已校验 Token 计量事实。
// 复用 model.UsageValues，避免与持久化更新结构重复定义字段。
type UsageResult = model.UsageValues

// Completion 携带一次已开始调用的终态计量结果与可选重放响应。
type Completion struct {
	Usage    UsageResult
	Response *model.ReplayResponse
}

// CallRequest 是模型运行时在请求上游前已知的可信事实：
// 身份与作用域、关联 ID、模型、供应商及发往上游的编译后 JSON 请求体
// （仅在存在 X-Call-ID 时计算指纹）。
type CallRequest struct {
	RunID     string
	CallID    string
	RequestID string
	UserID    string
	APIKeyID  int64
	Model     string
	Provider  string
	Streaming bool
	Body      []byte
}

// leaseInterval 按租期三分之一计算心跳与回收周期，下限 1ms 避免零值 ticker。
func leaseInterval(ttl time.Duration) time.Duration {
	// 三分之一租期给心跳和回收器留出多次续期窗口，避免单次延迟就误判过期。
	interval := ttl / 3
	if interval < time.Millisecond {
		// 极小或零租期会使 ticker 周期非正而 panic，下限钳到 1ms。
		return time.Millisecond
	}
	return interval
}

// writeContext 脱离客户端取消信号，同时保留有界超时。
// 调用方必须传入非 nil ctx；返回上下文保留 ctx 的值，但不继承其取消和 deadline，
// 只受 WriteTimeout（未配置时 5s）约束；调用方写完后须调用返回的 cancel 释放定时器。
func (r *UsageRecorder) writeContext(ctx context.Context) (context.Context, context.CancelFunc) {
	timeout := r.WriteTimeout
	if timeout <= 0 {
		// 零值或负值配置回退默认写超时，防止写库无界阻塞。
		timeout = defaultUsageWriteTimeout
	}
	// WithoutCancel 丢弃父取消信号与父 deadline 但保留上下文值；WithTimeout 只施加本次写库期限。
	return context.WithTimeout(context.WithoutCancel(ctx), timeout)
}

// leaseDuration 返回生效的 pending 调用租期；正值配置生效，否则回退默认租期。
func (r *UsageRecorder) leaseDuration() time.Duration {
	if r.LeaseDuration > 0 {
		// 仅正的显式配置覆盖默认值，零值或负值不视作有效租期。
		return r.LeaseDuration
	}
	return defaultLeaseDuration
}

// maxReplayBody 返回生效的响应正文重放上限；正值配置生效，否则回退 1 MiB 默认值。
func (r *UsageRecorder) maxReplayBody() int {
	if r.MaxReplayBody > 0 {
		// 仅正数上限生效，允许运维显式调小以控制数据库存储。
		return r.MaxReplayBody
	}
	return defaultMaxReplayBody
}

// validateUsageResult 在持久化边界强制计量不变量，
// 避免非法 provider/估算输入污染 Run 汇总。
func validateUsageResult(result UsageResult) error {
	if result.InputTokens < 0 || result.OutputTokens < 0 || result.CachedTokens < 0 || result.ReasoningTokens < 0 {
		// 负 Token 会污染聚合值，任何字段为负都拒绝写入。
		return errors.New("usage tokens must be non-negative")
	}
	if result.CachedTokens > result.InputTokens {
		// cached_tokens 是 prompt_tokens 的子集，不能大于输入总量。
		return errors.New("cached_tokens must not exceed prompt_tokens")
	}
	if result.ReasoningTokens > result.OutputTokens {
		// reasoning_tokens 属于输出子集，不能大于 completion_tokens。
		return errors.New("reasoning_tokens must not exceed completion_tokens")
	}
	if result.TotalTokens != result.InputTokens+result.OutputTokens {
		// 总量必须由输入与输出精确相加得到，拒绝调用方传入不一致的汇总值。
		return errors.New("total_tokens must equal prompt_tokens + completion_tokens")
	}
	if result.UsageSource != model.UsageSourceProvider && result.UsageSource != model.UsageSourceEstimated {
		// completed 行只能来自 provider 实测或估算；unknown 与空值不得伪装成成功计量来源。
		return errors.New("completed usage requires provider or estimated source")
	}
	return nil
}
