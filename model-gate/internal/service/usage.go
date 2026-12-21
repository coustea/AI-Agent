// usage.go 提供 Run 聚合查询业务：通过只读仓储接口读取原始聚合列，
// 再转换为公开的 RunUsage 统计模型。未知用量不会被伪装为零消耗。
package service

import (
	"context"

	"github.com/coustea/ModelGate/internal/model"
	"github.com/coustea/ModelGate/internal/repository"
)

// UsageService 负责按用户范围查询 Run 用量统计，覆盖该用户全部 API Key 的记录。
// 它只做聚合结果的公开契约转换，调用生命周期与持久化分别由 metering 和仓储实现负责；
// 构造后无可变状态，可并发调用，store 必须非 nil。
type UsageService struct {
	store repository.UsageQueryStore
}

// NewUsageService 注入只读仓储创建 Usage 统计服务；store 必须非 nil，
// 本函数不做 nil 校验，也不缓存查询结果或启动后台任务。
func NewUsageService(store repository.UsageQueryStore) *UsageService {
	// 服务只持有只读依赖，不持有数据库连接或事务状态。
	return &UsageService{store: store}
}

// ForRun 按 userID 范围聚合单个 runID 的用量统计，返回公开的 RunUsage 契约。
// 若该用户名下没有匹配记录（Run 不存在或属于其他用户），返回未记录状态的零值结构：
// 调用计数为 0、Input/Output/Total 为 nil、Cached/Reasoning 为 0、Complete 为 false、
// UsageSource 为 unknown，不返回错误。仓储查询失败时返回零值结构与原错误；
// 本方法不触发数据初始化或写入。
func (s *UsageService) ForRun(ctx context.Context, userID string, runID string) (model.RunUsage, error) {
	// 查询按 userID 隔离并只请求单个 Run；使用切片包装以满足批量仓储接口。
	rows, err := s.store.AggregateRunUsage(ctx, userID, []string{runID})
	if err != nil {
		// 存储错误原样上抛，由 Handler 映射 500；不把故障伪装成空用量。
		return model.RunUsage{}, err
	}
	if len(rows) == 0 {
		// 无记录时显式构造零值聚合，保持 unknown 与 nil Token 语义而不是返回错误或伪造 0 消耗。
		return runUsageFromAggregate(model.RunUsageAggregate{}), nil
	}
	// GROUP BY 对单个 Run 最多产生一行，且 SQL 已按 userID 过滤，直接转换首行。
	return runUsageFromAggregate(rows[0]), nil
}

// ForRuns 按 userID 范围在一次分组查询中聚合多个 runIDs，返回 runID 到 RunUsage 的映射。
// 空 runIDs 直接返回非 nil 空 map，不访问仓储；查询结果只包含存在记录且属于当前用户的 Run，
// 缺失或跨用户的 ID 不出现在 map 中。runIDs 需由调用方预先去重并限制数量，本方法不做校验；
// 仓储失败时返回 nil map 与错误。
func (s *UsageService) ForRuns(ctx context.Context, userID string, runIDs []string) (map[string]model.RunUsage, error) {
	// 预分配 map 容量减少扩容；返回非 nil map 以便 JSON 编码为空对象而不是 null。
	result := make(map[string]model.RunUsage, len(runIDs))
	if len(runIDs) == 0 {
		// 空输入短路，避免仓储生成空 IN 查询，保持空对象响应语义。
		return result, nil
	}
	rows, err := s.store.AggregateRunUsage(ctx, userID, runIDs)
	if err != nil {
		// 仓储错误返回 nil map，调用方应据此返回 500 而不是空结果。
		return nil, err
	}
	for _, row := range rows {
		// 只写入聚合结果中的 Run；缺失的 runID 不填充零值占位，客户端可据此区分无记录。
		result[row.RunID] = runUsageFromAggregate(row)
	}
	return result, nil
}

// runUsageFromAggregate 把仓储聚合列转换为公开 RunUsage 契约。
// ModelCalls 只统计终态调用（completed + unknown），PendingCalls 单独暴露；
// InputTokens/OutputTokens/TotalTokens 直接保留 SQL 的 NULL 指针（无 completed 行时为 nil），
// 因此 unknown 不会被伪装为零消耗；Cached/Reasoning 由 SQL COALESCE 聚合为 0。
// Complete 仅在存在调用记录且没有 pending/unknown 时为 true；UsageSource 按 completed 行的来源统计。
func runUsageFromAggregate(row model.RunUsageAggregate) model.RunUsage {
	// 汇总所有已落库调用行数，用于区分从未有过记录（false）与全部 completed（true）的 Run。
	recorded := row.CompletedCalls + row.PendingCalls + row.UnknownCalls
	// Token 指针直接透传 SQL 汇总：没有 completed 行时为 nil，序列化为 null 而不是伪造零消耗。
	return model.RunUsage{
		ModelCalls:      row.CompletedCalls + row.UnknownCalls,
		PendingCalls:    row.PendingCalls,
		UnknownCalls:    row.UnknownCalls,
		InputTokens:     row.InputTokens,
		OutputTokens:    row.OutputTokens,
		TotalTokens:     row.TotalTokens,
		CachedTokens:    row.CachedTokens,
		ReasoningTokens: row.ReasoningTokens,
		// 只要仍有 pending 或 unknown 就不能宣称完整；无任何记录的 Run 也为 false。
		Complete: recorded > 0 && row.PendingCalls == 0 && row.UnknownCalls == 0,
		// 来源只看 completed 行，unknown/pending 不参与映射，保持 unknown 语义。
		UsageSource: runUsageSource(row.ProviderCalls, row.EstimatedCalls),
	}
}

// runUsageSource 根据 completed 行中的 provider/estimated 计数映射公开来源：
// 两者都存在为 mixed，仅有其一分别返回 provider 或 estimated，两者都为 0 返回 unknown。
// 该函数只消费 completed 统计，pending 与 unknown 行不计入来源判定。
func runUsageSource(providerCalls, estimatedCalls int64) string {
	// 按完成行来源计数决定唯一公开标签：优先判 mixed，两者均无时明确 unknown。
	switch {
	case providerCalls > 0 && estimatedCalls > 0:
		// 只有 completed 中 provider 与 estimated 并存才标记 mixed。
		return "mixed"
	case providerCalls > 0:
		// 全部 completed 均来自 provider（或仅 provider 有值）。
		return model.UsageSourceProvider
	case estimatedCalls > 0:
		// 全部 completed 均来自估算，调用方据此知道数值非供应商回传。
		return model.UsageSourceEstimated
	default:
		// 无 completed 来源（Run 无记录或仅 pending/unknown）返回 unknown，不能默认为 provider/estimated。
		return model.UsageSourceUnknown
	}
}
