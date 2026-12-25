// usage.go 定义 Usage 契约、记录器配置与过期 pending 回收。
// 调用生命周期（Pending、幂等、租约、终态结算）在 call.go；回收循环按租期扫描过期
// pending 并转为 unknown，与心跳共用 leaseInterval 节奏。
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

// recoveryInterval 返回后台回收扫描间隔：取租期的三分之一并以 defaultRecoveryInterval 封顶。
// 心跳按同一基础间隔续期，避免租约过期前没有续租机会；回收扫描也使用该节奏，
// 同时封顶避免长租期下过期 pending 行回收过慢；调用方须保证 r 非 nil。
func (r *UsageRecorder) recoveryInterval() time.Duration {
	// 复用与 keepLease 相同的 leaseInterval 计算，保留租期内多次探测窗口，且下界由 leaseInterval 钳到 1ms。
	interval := leaseInterval(r.leaseDuration())
	// 长租期时回收扫描不应跟着拉长；封顶到默认 10 秒，让崩溃遗留的 pending 行及时转为 unknown。
	if interval > defaultRecoveryInterval {
		return defaultRecoveryInterval
	}
	return interval
}

// RecoverExpiredCalls 把所有租约已过期的 pending 行原子转为 unknown。
// 条件更新由仓储保证多实例并发安全，也不会覆盖已完成的调用。
// 判定使用调用时的 UTC 当前时间，范围覆盖全部用户与 API Key；ctx 仅提供上下文值，
// 写库由 writeContext 脱离客户端取消并施加有界超时。返回本次实际转换的行数；
// 接收者或仓储缺失、存储失败时返回错误且不返回部分计数。调用会写库，不影响本进程内
// 仍持有有效租约的活跃调用（其心跳持续续期）。
func (r *UsageRecorder) RecoverExpiredCalls(ctx context.Context) (int64, error) {
	// 记录器或仓储缺失时失败关闭，不能静默把回收当作成功而留下无人收尾的 pending 行。
	if r == nil || r.store == nil {
		return 0, errors.New("usage recorder has no repository")
	}
	// 统一使用 UTC 当前时间作为过期边界，与 pending 记录和心跳写入的租约时间保持同一时区口径。
	now := time.Now().UTC()
	// 写库上下文保留 ctx 的值但脱离其取消信号并施加 WriteTimeout，关闭流程取消 ctx 后也能完成有界收尾或超时返回。
	wctx, cancel := r.writeContext(ctx)
	// 释放 WithTimeout 派生的定时器，避免每次回收遗留计时资源。
	defer cancel()
	// 条件 UPDATE 由仓储原子筛选 status=pending 且租约已过期的行，多实例并发执行也不会重复覆盖或改写 completed。
	recovered, err := r.store.UpdateExpiredPendingAsUnknown(wctx, now)
	if err != nil {
		// 存储错误直接返回给启动流程或 RunRecovery；不能把失败当成回收数为 0。
		return 0, err
	}
	// 返回实际转换行数；并发实例可能先一步回收，得到 0 属于正常。
	return recovered, nil
}

// RunRecovery 按固定间隔回收过期调用，直到 ctx 结束；通常以独立 goroutine 运行。
// 间隔由 recoveryInterval 计算并在进入循环前固定；ctx 取消后停止循环并释放 ticker
// （正在回收时等当前写库返回；select 不保证取消优先，取消与 ticker 同时就绪时可能多执行一轮）。
// 单次回收错误只记错误日志并等待下一轮，不终止后台循环；本方法不返回错误，
// 调用方需用 WaitGroup 等待其退出后再关闭数据库等依赖。
// 前置条件：r 非 nil 且 Log 非 nil（由 NewUsageRecorder 构造保证）。
func (r *UsageRecorder) RunRecovery(ctx context.Context) {
	interval := r.recoveryInterval()
	// 在进入循环前创建一次 ticker，所有轮次复用同一节奏，并在函数返回时通过 defer Stop 释放底层定时器。
	ticker := time.NewTicker(interval)
	defer ticker.Stop()
	// 阻塞等待下一轮回收或取消信号；select 不保证取消优先，若取消与 ticker 同时就绪可能再执行一轮有界回收。
	for {
		select {
		case <-ctx.Done():
			// ctx 取消后退出循环；defer 释放 ticker，调用方通过 WaitGroup 等该协程结束再关闭依赖。
			return
		case <-ticker.C:
			// 单轮回收使用有界写库上下文；错误与回收数量只用于日志观察，不向上传播也不中断循环。
			if n, err := r.RecoverExpiredCalls(ctx); err != nil {
				r.Log.Error("recover expired usage calls failed", zap.Error(err))
			} else if n > 0 {
				// 只有实际回收了过期行才输出告警级摘要，避免每轮空扫描刷日志。
				r.Log.Warn("recovered expired pending usage calls", zap.Int64("count", n))
			}
		}
	}
}
