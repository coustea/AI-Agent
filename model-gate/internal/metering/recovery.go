// recovery.go 负责启动时和后台定时回收租约已过期的 pending 调用。
// 长流式调用通过 call.go 的 keepLease 持续续租，不会被误回收；
// 具体原子条件更新由注入的仓储实现完成。
// 属于 metering 包的调用终态兜底路径：只把过期 pending 转为 unknown，不处理正常结算、
// 幂等请求判定或用户范围筛选。
package metering

import (
	"context"
	"errors"
	"time"

	"go.uber.org/zap"
)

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
