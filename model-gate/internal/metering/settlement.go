// settlement.go 负责单次调用响应侧的 Usage 结算与日志归属。
// 它不处理 HTTP 响应模式、响应解析或 Token 估算；ResponseWriter 负责观察响应并触发结算。
// 属于 metering 包的响应结算衔接层：自身不直接访问仓储，终态持久化委托 UsageRecorder。
package metering

import (
	"context"

	"github.com/coustea/ModelGate/internal/logger"
	"github.com/coustea/ModelGate/internal/model"
	"go.uber.org/zap"
)

// CallMetadata 是日志关联需要的不可变调用信息。
type CallMetadata struct {
	Model    string
	Provider string
	RunID    string
	CallID   string
}

// CallSettlement 持有一次已登记调用从 pending 到终态的结算依赖。
type CallSettlement struct {
	// RequestCtx 是客户端原始请求上下文，用于区分客户端断开与租约失效；
	// 它不会随租约心跳取消，与 Call.Context() 不同。
	RequestCtx context.Context
	Call       *Call
	Facts      ContextFacts
	Recorder   *UsageRecorder
	Meta       CallMetadata
	Log        *zap.Logger
}

// ctx 返回已登记调用的请求上下文（Call.Context）；租约失效时该上下文会被取消，
// 因此用于识别调用上下文失效，判断客户端是否断开始终应使用 RequestCtx。
// 调用前置条件：s 与 s.Call 非 nil。
func (s *CallSettlement) ctx() context.Context {
	// 统一返回 Call 持有的请求上下文，使结算写库、日志请求 ID 与租约取消判定共享同一上下文实例。
	return s.Call.Context()
}

// LogFields 返回响应生命周期日志共享的结构化字段。
// 基础字段包含从调用上下文提取的 request_id（缺失时跳过）以及 run_id、model、provider，
// 仅当 Meta.CallID 非空时追加 call_id；extra 原样追加在末尾，用于补充错误、原因等字段。
// 不修改 CallSettlement 或 Meta，返回新切片供 zap 使用。
func (s *CallSettlement) LogFields(extra ...zap.Field) []zap.Field {
	fields := []zap.Field{
		// 请求 ID 从调用上下文读取，缺失时由 RequestIDField 生成 zap.Skip，不输出空值字段。
		logger.RequestIDField(s.ctx()),
		zap.String("run_id", s.Meta.RunID),
		zap.String("model", s.Meta.Model),
		zap.String("provider", s.Meta.Provider),
	}
	// call_id 是可选幂等键，仅在请求携带 X-Call-ID 时输出，避免普通调用的日志出现空字段。
	if s.Meta.CallID != "" {
		fields = append(fields, zap.String("call_id", s.Meta.CallID))
	}
	// 调用方附加字段追加在共享字段之后，用于补充错误或原因等上下文，不修改内部 Meta。
	return append(fields, extra...)
}

// Complete 持久化归一化后的 Usage：非流式在写出最终响应前调用，流式在流结束时调用。
// 写库失败不丢模型响应：立即尽力写 unknown，只有该兜底也失败时才留待租约恢复收尾。
// result 必须满足 validateUsageResult 的全部约束（非负、cached<=input、reasoning<=output、
// total=input+output，UsageSource 为 provider 或 estimated），response 为可选重放快照，仅当调用满足
// 重放条件时由 CompleteCall 持久化。本方法不返回错误、不向客户端写响应；所有失败只记日志，
// 由 unknown 兜底或后台租约回收收尾，响应写出仍由调用方负责。
// 前置条件：Recorder、Call 与 Log 非 nil（由响应写出器构造保证）。
func (s *CallSettlement) Complete(result UsageResult, response *model.ReplayResponse) {
	// 原子尝试把 pending 行转为 completed 并写入归一化 Usage 与可选重放快照；CompleteCall 内部会停止心跳并通过有界写库上下文落库。
	if err := s.Recorder.CompleteCall(s.ctx(), s.Call, Completion{Usage: result, Response: response}); err != nil {
		// 持久化失败只记日志、不向调用方返回错误，确保已获取的上游模型响应仍能写出给客户端。
		s.Log.Error("persist usage failed", s.LogFields(zap.Error(err))...)
		// 尽力显式写入 unknown，避免留下没有租约的 pending 行；若数据库仍不可用，
		// 后台恢复会在租约过期后完成收尾。
		if unknownErr := s.Recorder.MarkUnknown(s.ctx(), s.Call); unknownErr != nil {
			// 兜底写 unknown 也失败时只记录原因；心跳已停止，租约过期后由后台恢复把该 pending 行转为 unknown。
			s.Log.Error("mark usage unknown after completion failure", s.LogFields(zap.Error(unknownErr))...)
		}
	}
}

// Unknown 记录 unknown 终态。unknown 不等于零消耗：落库 Token 清零，Run 聚合
// 会报告统计不完整。
// reason 与 cause 仅用于日志诊断，不改变落库 unknown 的语义；cause 为 nil 时不附加错误字段。
// 本方法不返回错误：写库失败只记录日志并由租约恢复兜底，适用于调用已失败或进入收尾的路径。
// 前置条件：Recorder、Call 与 Log 非 nil；重复调用由 UsageRecorder.MarkUnknown 的幂等语义保护。
func (s *CallSettlement) Unknown(reason string, cause error) {
	// 复用共享日志字段并把 reason 作为结构化键，便于按调用检索触发 unknown 的具体路径。
	fields := s.LogFields(zap.String("reason", reason))
	// 仅在存在底层原因时附加 zap 错误字段，避免 nil 错误产生无意义日志字段。
	if cause != nil {
		fields = append(fields, zap.Error(cause))
	}
	// 先记录告警再尝试写库，即使后续持久化失败也保留触发 unknown 的原始原因。
	s.Log.Warn("usage unavailable, marking call unknown", fields...)
	// 通过 UsageRecorder 原子地把 pending 转为 unknown 并停止心跳；写库上下文脱离调用取消并受有界超时约束。
	if err := s.Recorder.MarkUnknown(s.ctx(), s.Call); err != nil {
		// 写库失败只记录错误并依赖租约过期回收兜底；本方法处于收尾路径，不再向上返回错误。
		s.Log.Error("persist unknown usage failed", s.LogFields(zap.String("reason", reason), zap.Error(err))...)
	}
}
