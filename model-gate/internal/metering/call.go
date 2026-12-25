// call.go 负责单次模型调用在仓储中的生命周期：Pending 登记、
// 请求指纹幂等、租约心跳、completed/unknown 终态结算及响应侧 CallSettlement 结算包装。
// 模型运行时只传入请求身份与请求体，返回 Call 句柄或 Replay 指令；
// 具体 SQL 与唯一键判定由 repository 实现，本文件只负责业务状态机。
package metering

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strings"
	"sync"
	"time"

	"github.com/coustea/ModelGate/internal/logger"
	"github.com/coustea/ModelGate/internal/model"
	"go.uber.org/zap"
)

// Call 是一条已落库 pending 用量记录的不透明句柄。
// 租约丢失时其 Context 会被取消，中止无法再安全记录的上游生成；
// 调用方必须通过 CompleteCall 或 MarkUnknown 结束每个 Call。
type Call struct {
	id        int64
	apiKeyID  int64
	callID    string
	streaming bool
	userID    string

	mu             sync.Mutex
	leaseExpiresAt time.Time

	leaseDone     chan struct{}
	stopHeartbeat context.CancelFunc
	cancelRequest context.CancelFunc
	ctx           context.Context
}

// Context 返回上游模型请求使用的上下文：
// 调用方上下文结束或租约无法续期时会被取消。
// 取消只中止上游生成，不会写入终态，调用方仍须显式结算该 Call。
func (c *Call) Context() context.Context {
	return c.ctx
}

// scope 返回该调用所属的用户与 API Key 范围，供仓储条件更新使用。
func (c *Call) scope() model.UsageScope {
	// 每次条件更新都携带同一认证范围，防止跨用户或跨 API Key 改写用量行。
	return model.UsageScope{UserID: c.userID, APIKeyID: c.apiKeyID}
}

// leaseDeadline 返回最后一次成功持久化的租约截止时间。
func (c *Call) leaseDeadline() time.Time {
	// 租约判断只采用已确认的截止时间，不能把未落库的续租意图当作有效租约。
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.leaseExpiresAt
}

// setLeaseDeadline 记录一次成功的租约续期。
func (c *Call) setLeaseDeadline(deadline time.Time) {
	// 仅仓储确认续期成功后调用，并加锁避免与心跳循环的读取竞争。
	c.mu.Lock()
	c.leaseExpiresAt = deadline
	c.mu.Unlock()
}

// stopLease 停止后续心跳续期并释放派生的请求上下文：先取消心跳循环并等待
// 在途续期退出，再取消上游请求上下文。它可重复调用；续期与终态更新的竞争
// 由仓储的 status=pending 条件更新防护。
func (c *Call) stopLease() {
	// 终态更新返回或结算中止后取消心跳循环，阻止后续新的续期。
	c.stopHeartbeat()
	// 等待心跳协程完全退出，确保其在途续期写库已经结束。
	<-c.leaseDone
	// 最后取消上游请求上下文，释放不再需要保留的生成连接。
	c.cancelRequest()
}

// Replay 是已完成且可重放的非流式响应；复用持久化模型，避免重复结构与转换。
// 模型服务只负责写出状态码、响应头（含 ContentType）和正文；
// 是否可重放完全由 UsageRecorder 根据持久化状态决定。
type Replay = model.ReplayResponse

// BeginResult 要么是新建并持有的 pending Call，要么是 Replay 指令。
type BeginResult struct {
	Call   *Call
	Replay *Replay
}

// CallConflict 是面向用户的安全终态幂等冲突。所有查询与
// 状态判断都在 metering 内完成，HTTP 层只把它映射为 409。
type CallConflict struct {
	Message string
}

// Error 返回稳定的客户端冲突原因。
func (e *CallConflict) Error() string { return e.Message }

// BeginCall 在调用上游前登记一条 pending 记录。
//
// 前置条件：UserID 必须非空且 APIKeyID > 0（否则返回普通错误）；
// CallID 非空时 Body 必须为合法 JSON（否则返回包裹 ErrInvalidRequest 的错误，上层映射为 400）。
// 携带 X-Call-ID 时还会完成全部幂等状态判定：已完成且可重放返回 Replay；
// 确认冲突（包括刚过期的 pending 租约）返回 CallConflict；
// 状态无法确认时返回普通存储错误。
// 任何错误下调用方都必须停止：不确定的数据库状态绝不能导致重复调用上游。
// 成功新建时返回已启动后台心跳的 Call，调用方必须负责最终结算。
func (r *UsageRecorder) BeginCall(ctx context.Context, in CallRequest) (BeginResult, error) {
	// 记录器或仓储缺失时失败关闭，避免静默跳过计量登记继续调用上游。
	if r == nil || r.store == nil {
		return BeginResult{}, errors.New("usage recorder has no repository")
	}
	// UserID 与 APIKeyID 共同构成读写 scope 与租户隔离边界；
	// 幂等唯一键为 (api_key_id, call_id)。
	if in.UserID == "" || in.APIKeyID <= 0 {
		return BeginResult{}, errors.New("usage scope is incomplete")
	}
	var requestHash string
	// 只有分配了 X-Call-ID 才计算请求指纹；无 ID 请求不承诺幂等重放。
	if in.CallID != "" {
		hash, err := requestFingerprint(in.Body)
		if err != nil {
			// 请求体不是合法 JSON 时无法生成可比指纹，必须在登记前拒绝。
			return BeginResult{}, fmt.Errorf("%w: invalid request body", ErrInvalidRequest)
		}
		requestHash = hash
	}

	// 时间统一使用 UTC，避免数据库时间、租约比较受本地时区影响。
	now := time.Now().UTC()
	// 租期覆盖本次调用；截止时间随 pending 记录持久化，作为崩溃恢复依据。
	ttl := r.leaseDuration()
	leaseExpires := now.Add(ttl)
	record := buildPendingRecord(in, requestHash, now, leaseExpires)

	// 写库上下文脱离客户端取消但有界超时：客户端断开不应中止登记，数据库故障也不能无限阻塞。
	wctx, cancel := r.writeContext(ctx)
	created, err := r.store.CreatePending(wctx, record)
	// 立即释放超时定时器，避免成功或错误分支泄漏上下文资源。
	cancel()
	if err != nil {
		// 连接、事务等存储故障无法证明状态；返回错误让 HTTP 层以 503 失败关闭。
		return BeginResult{}, err
	}
	if created {
		// 只有确认 pending 行落库后才启动心跳，避免对不存在的行后台续期。
		return BeginResult{Call: r.activateCall(ctx, record, ttl)}, nil
	}
	if in.CallID == "" {
		// 没有幂等键却发生唯一冲突说明存储约束或状态异常，不能当作可重试成功。
		return BeginResult{}, errors.New("register pending call: unexpected duplicate without call ID")
	}
	// 唯一键冲突只说明可能已有记录占用该键；
	// 用有超时的上下文重读，并完全依据其状态判断。
	// 重读必须沿用同一 UserID/APIKeyID 范围，不能只按 call_id 跨租户探测。
	scope := model.UsageScope{UserID: in.UserID, APIKeyID: in.APIKeyID}
	return r.resolveExistingCall(ctx, scope, in.CallID, requestHash, now)
}

// resolveExistingCall 处理 BeginCall 的唯一键冲突分支：
// 重新读取持久化记录并按指纹/状态语义判定；
// 最多重读 3 次，状态持续变化时按无法确认失败关闭；
// 记录缺失或不可读属于存储故障，绝不代表可以转发。
func (r *UsageRecorder) resolveExistingCall(ctx context.Context, scope model.UsageScope, callID, requestHash string, now time.Time) (BeginResult, error) {
	// 过期 pending 的条件更新可能与其它实例续租/完成竞争，因此只做有限次重读。
	for attempt := 0; attempt < 3; attempt++ {
		existing, err := r.findByCallID(ctx, scope, callID)
		if err != nil {
			// 读取失败无法证明现有记录状态，必须阻止本次上游调用。
			return BeginResult{}, fmt.Errorf("read existing call: %w", err)
		}
		if existing == nil {
			// 唯一冲突理应存在记录；查不到说明存储可见性或数据异常，不能退回新建。
			return BeginResult{}, errors.New("call ID conflict without a readable existing record")
		}
		if existing.RequestHash != requestHash {
			// 同一 X-Call-ID 对应不同请求体属于客户端冲突，即使旧记录已完成也不能重放。
			return BeginResult{}, &CallConflict{Message: "call ID already used with a different request"}
		}

		switch existing.Status {
		case model.UsageStatusPending:
			// 租约未过期说明另一个调用仍在进行中；租约已过期则原子转为 unknown。
			if existing.LeaseExpiresAt != nil && now.Before(*existing.LeaseExpiresAt) {
				return BeginResult{}, &CallConflict{Message: "call ID is still in progress"}
			}
			// 条件更新同样使用有界且脱离客户端取消的写上下文，避免回收判定被途中打断。
			wctx, cancel := r.writeContext(ctx)
			// 只命中仍为 pending 且租约已过期的行，防止误伤其它实例刚续租或已完成的记录。
			_, err := r.store.UpdatePendingAsUnknownIfExpired(wctx, existing.ID, scope, now)
			cancel()
			if err != nil {
				return BeginResult{}, fmt.Errorf("expire stale pending call: %w", err)
			}
			// 条件更新后重新读取：其它实例可能已在这段时间完成调用或续租。
			continue

		case model.UsageStatusCompleted:
			// 流式响应不持久化完整正文，重复请求无法安全重放，只能按冲突拒绝。
			if existing.Streaming {
				return BeginResult{}, &CallConflict{Message: "call ID already completed as streaming request and cannot be replayed"}
			}
			if replay := buildReplay(existing); replay != nil {
				// 快照完整时直接返回持久化响应，不重新调用上游。
				return BeginResult{Replay: replay}, nil
			}
			// 已完成但缺少可重放快照时同样拒绝，避免把空响应伪装成原结果。
			return BeginResult{}, &CallConflict{Message: "call ID already completed without replayable response"}

		case model.UsageStatusUnknown:
			// unknown 代表上一次调用结果不可确认，不能重新执行，以免重复计费或重复副作用。
			return BeginResult{}, &CallConflict{Message: "call ID already ended without usage"}

		default:
			// 未识别状态按冲突失败关闭，不假设可以安全重试。
			return BeginResult{}, &CallConflict{Message: "call ID conflict"}
		}
	}
	// 重试耗尽仍无法确认幂等性，返回普通错误供上层失败关闭。
	return BeginResult{}, errors.New("call ID state kept changing; cannot confirm idempotency")
}

// findByCallID 按已认证 API Key 范围读取单条记录。
// 唯一约束是 (api_key_id, call_id)，不能只用 call_id 查询。
func (r *UsageRecorder) findByCallID(ctx context.Context, scope model.UsageScope, callID string) (*model.UsageRecord, error) {
	// 幂等查询虽然只读，也使用有界且脱离客户端取消的上下文，避免判定被中途取消或无限等待。
	wctx, cancel := r.writeContext(ctx)
	defer cancel()
	return r.store.FindCall(wctx, scope, callID)
}

// buildReplay 只在持久化记录保存了完整重放快照且请求为非流式时返回响应。
func buildReplay(record *model.UsageRecord) *Replay {
	// 缺少状态码或正文视为快照不完整；流式记录永远不允许重放。
	if record == nil || record.Streaming || record.Replay == nil ||
		record.Replay.Status == 0 || record.Replay.Body == "" {
		return nil
	}
	return record.Replay
}

// activateCall 为 pending 行创建请求上下文与租约心跳。
func (r *UsageRecorder) activateCall(parent context.Context, record *model.UsageRecord, ttl time.Duration) *Call {
	// callCtx 供上游请求监听；租约失效时心跳可单独取消它，而不影响父上下文。
	callCtx, cancelRequest := context.WithCancel(parent)
	// leaseCtx 只控制后台续租循环，stopHeartbeat 取消它即可让 keepLease 退出。
	leaseCtx, cancelLease := context.WithCancel(parent)
	callID := ""
	if record.CallID != nil {
		// CallID 为可选指针，仅携带 X-Call-ID 的记录才有值。
		callID = *record.CallID
	}
	call := &Call{
		id:        record.ID,
		apiKeyID:  record.APIKeyID,
		callID:    callID,
		streaming: record.Streaming,
		userID:    record.UserID,
		// buildPendingRecord 总会设置 LeaseExpiresAt，这里直接取初始截止时间供心跳判断。
		leaseExpiresAt: *record.LeaseExpiresAt,
		leaseDone:      make(chan struct{}),
		stopHeartbeat:  cancelLease,
		cancelRequest:  cancelRequest,
		ctx:            callCtx,
	}
	// 在返回句柄前启动后台续租；stopLease 通过 leaseDone 等待该协程完全退出。
	go r.keepLease(leaseCtx, call, ttl)
	return call
}

// keepLease 以三分之一租期为间隔续租 pending 行。
// 若续租持续失败直到已确认的截止时间过去，
// 或仓储说明该行已不再是 pending，则取消派生请求上下文，避免无法记录的生成继续运行。
func (r *UsageRecorder) keepLease(ctx context.Context, call *Call, ttl time.Duration) {
	defer close(call.leaseDone)
	interval := leaseInterval(ttl)
	// 三分之一租期留出多次续租机会；退出时显式停止 ticker 释放定时器资源。
	ticker := time.NewTicker(interval)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			// stopHeartbeat 或父上下文取消时退出；select 不保证取消优先，
			// 若取消与 ticker 同时就绪可能再执行一轮续期。
			return
		case now := <-ticker.C:
			if !now.Before(call.leaseDeadline()) {
				// 已无法证明租约有效；停止生成，
				// 避免回收程序把仍在进行的调用标为 unknown。
				call.cancelRequest()
				return
			}
			// 续租截止时间以当前时刻重新计算，避免把调度延迟累积进下一次租期。
			next := time.Now().UTC().Add(ttl)
			// writeContext 会用 WithoutCancel 剥离 leaseCtx 的取消信号，只施加有界超时；
			// 因此 stopLease 取消心跳后，在途续期仍会写完或超时，随后等待 leaseDone 退出。
			wctx, cancel := r.writeContext(ctx)
			renewed, err := r.store.UpdateLease(wctx, call.id, call.scope(), next, time.Now().UTC())
			cancel()
			if err != nil {
				// 单次续租失败先记日志并重试；直到本地已确认截止时间耗尽才取消上游，
				// 给短暂数据库抖动留恢复窗口。
				r.Log.Error("renew usage lease failed",
					zap.Int64("usage_id", call.id), zap.Error(err))
				continue
			}
			if !renewed {
				// 该行已不再是 pending：回收程序或其它进程已拥有其终态，
				// 立即取消本次生成。
				call.cancelRequest()
				return
			}
			// 仅在仓储确认续租成功后推进本地截止时间，失败不能虚增租约。
			call.setLeaseDeadline(next)
		}
	}
}

// allowsReplay 判断响应是否满足持久化重放条件：仅带 Call-ID 的非流式 2xx 正文，
// 且正文大小不超过配置上限；超大正文仍完成计量，但不保存快照。
func (r *UsageRecorder) allowsReplay(call *Call, status, bodyLen int) bool {
	// 条件必须全部满足；空正文也不保存快照，避免把不完整响应当作可复用结果。
	return call != nil && call.callID != "" && !call.streaming &&
		status >= 200 && status < 300 && bodyLen > 0 && bodyLen <= r.maxReplayBody()
}

// CompleteCall 原子地把 pending 行转为 completed，持久化 Usage，
// 并可选保存有界且可重放的非流式响应；
// 绝不覆盖已被回收程序或其它进程终结的行。
// 无论成功、校验失败还是写库失败都会停止心跳；未成功写入的 pending 行交由后台回收处理。
func (r *UsageRecorder) CompleteCall(ctx context.Context, call *Call, completion Completion) error {
	if r == nil || r.store == nil {
		return errors.New("usage recorder has no repository")
	}
	if call == nil {
		return errors.New("cannot complete a nil call")
	}
	if err := validateUsageResult(completion.Usage); err != nil {
		// 非法计量值不写库；先停租约，让该行按过期路径由回收程序转为 unknown。
		call.stopLease()
		return err
	}

	// 统一 UTC 时间戳，避免数据库时间与租约判断受本地时区影响。
	now := time.Now().UTC()
	update := model.CompletionUpdate{
		UsageValues: completion.Usage,
		UpdatedAt:   now,
	}

	// 只有满足重放条件的响应才保存快照；非重放调用、非 2xx 或超限正文都只记 completed。
	if completion.Response != nil && r.allowsReplay(call, completion.Response.Status, len(completion.Response.Body)) {
		update.Replay = completion.Response
	}

	// 终态写库脱离客户端取消并使用有界超时：调用方断开后仍应尝试记录已完成的用量。
	wctx, cancel := r.writeContext(ctx)
	// 条件更新以 id + 认证 scope 为边界，只允许 pending 行转为 completed。
	updated, err := r.store.UpdatePendingAsCompleted(wctx, call.id, call.scope(), update)
	cancel()
	// 终态更新在途时保持租约续期，结束后无论成败都停止心跳，
	// 确保写库失败时可由后台恢复。
	call.stopLease()
	if err != nil {
		// 写库失败不伪造成功；心跳已停止，仍为 pending 的行会在租约过期后由回收流程处理。
		return fmt.Errorf("persist completed usage: %w", err)
	}
	if !updated {
		// 条件更新未命中说明该行已非 pending，绝不能覆盖别的进程写下的终态。
		return errors.New("call is no longer pending; final usage was not overwritten")
	}
	return nil
}

// MarkUnknown 原子地记录 unknown 终态。unknown 是真实状态而非零消耗：
// Token 清零且 usage_source=unknown，
// Run 聚合因此显示统计不完整而不是零消耗。
// 无论更新成败都会停止心跳；条件更新未命中时重读确认是否已是等价的 unknown。
func (r *UsageRecorder) MarkUnknown(ctx context.Context, call *Call) error {
	if r == nil || r.store == nil {
		return errors.New("usage recorder has no repository")
	}
	if call == nil {
		return errors.New("cannot mark a nil call unknown")
	}
	now := time.Now().UTC()
	// 终态写库脱离客户端取消并有界超时，避免客户端断开后 pending 行长期滞留。
	wctx, cancel := r.writeContext(ctx)
	updated, err := r.store.UpdatePendingAsUnknown(wctx, call.id, call.scope(), now)
	cancel()
	// 终态更新完成前保持续租；失败时仍停止心跳，
	// 让后台回收最终把该行标为 unknown。
	call.stopLease()
	if err != nil {
		return fmt.Errorf("persist unknown usage: %w", err)
	}
	if updated {
		return nil
	}
	// 回收程序可能已把同一行标为 unknown，该终态等价，视为成功；
	// 绝不覆盖 completed。
	// 条件更新未命中后只在同一 scope 内重读确认，避免跨租户误判状态。
	readCtx, cancelRead := r.writeContext(ctx)
	defer cancelRead()
	status, found, err := r.store.GetStatus(readCtx, call.id, call.scope())
	if err != nil {
		return fmt.Errorf("read call state after unknown update: %w", err)
	}
	if !found {
		return errors.New("read call state after unknown update: record not found")
	}
	if status == model.UsageStatusUnknown {
		// 其它路径已终结为 unknown，本次标记幂等成功。
		return nil
	}
	// 其它终态（如 completed）不能被 unknown 覆盖，返回冲突错误。
	return fmt.Errorf("call is %s, cannot mark unknown", status)
}

// requestFingerprint 返回规范化请求体的 SHA-256 摘要；仅在调用方提供 Call-ID 时使用。
func requestFingerprint(body []byte) (string, error) {
	// 先做 JSON 规范化，使仅空白或键顺序不同的等价请求得到同一指纹。
	canonical, err := canonicalRequest(body)
	if err != nil {
		return "", err
	}
	// 只持久化 SHA-256 十六进制摘要，不保存原始请求体。
	digest := sha256.Sum256(canonical)
	return hex.EncodeToString(digest[:]), nil
}

// buildPendingRecord 根据可信调用身份构造待持久化的 pending 记录，不执行数据库写入。
// 初始状态为 pending、来源为 unknown，并写入本次租约截止时间。
func buildPendingRecord(in CallRequest, requestHash string, now, leaseExpires time.Time) *model.UsageRecord {
	record := &model.UsageRecord{
		RunID:     in.RunID,
		RequestID: in.RequestID,
		UserID:    in.UserID,
		APIKeyID:  in.APIKeyID,
		Model:     in.Model,
		Provider:  in.Provider,
		Status:    model.UsageStatusPending,
		// 尚未产生真实计量结果，来源显式标 unknown，避免默认值被误读为 provider。
		UsageSource: model.UsageSourceUnknown,
		Streaming:   in.Streaming,
		RequestHash: requestHash,
		CreatedAt:   now,
		UpdatedAt:   now,
		// 租约为指针字段：显式写入本次截止时间，供冲突判断与过期回收区分“未设置”。
		LeaseExpiresAt: &leaseExpires,
	}
	if in.CallID != "" {
		// 复制到局部变量再取地址，避免记录引用调用方入参字段的内存。
		callID := in.CallID
		record.CallID = &callID
	}
	return record
}

// canonicalRequest 返回按键排序、保留数字字面量并拒绝尾随数据的 JSON，
// 是 X-Call-ID 指纹的唯一计算方式。
func canonicalRequest(raw []byte) ([]byte, error) {
	decoder := json.NewDecoder(bytes.NewReader(raw))
	// UseNumber 阻止数字经 float64 转换丢失精度或改写数字表示，确保指纹基于原始字面量。
	decoder.UseNumber()
	var value any
	if err := decoder.Decode(&value); err != nil {
		return nil, err
	}
	var trailing any
	// 第二次 Decode 必须恰为 io.EOF；尾随第二个值或非法字节会让同一请求体产生歧义。
	if err := decoder.Decode(&trailing); err != io.EOF {
		return nil, errors.New("unexpected trailing data")
	}
	// json.Marshal 对对象键按字典序确定性输出，重新编码得到稳定规范化字节。
	return json.Marshal(value)
}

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

// 重放快照中单个响应头值的长度上限，防止异常上游用超长头撑大数据库 replay_json。
const maxReplayHeaderJSON = 4 << 10

// CaptureReplay 只在调用满足持久化重放条件时构建响应快照；
// 非重放路径跳过正文与响应头复制，避免每个成功响应都产生无用副本。
// status/contentType 取最终准备写出的值，header 只读取白名单安全头，body 为最终正文副本；
// 返回 nil 表示不持久化快照。调用前 Recorder 必须可用；本方法无副作用，不写库。
func (s *CallSettlement) CaptureReplay(status int, contentType string, header http.Header, body []byte) *model.ReplayResponse {
	if !s.Recorder.allowsReplay(s.Call, status, len(body)) {
		// 是否重放由 UsageRecorder 统一判定（带 Call-ID、非流式、2xx、正文非空且不超上限）；不满足直接跳过复制。
		return nil
	}
	// 只保存白名单安全头与字符串化正文；Content-Type 单独存字段，长度由 WriteReplay 按当前正文重建。
	return &model.ReplayResponse{
		Status:      status,
		ContentType: contentType,
		Headers:     captureReplayHeaders(header),
		Body:        string(body),
	}
}

// captureReplayHeaders 只为可重放的非流式响应保存安全且有意义的响应头；Content-Type
// 由 ReplayResponse.ContentType 单独保存，请求 ID、CORS、日期和 hop-by-hop 头不落库。
// 仅读取固定白名单、合并同名多值并跳过超过 4KiB 的值；不修改输入 header，始终返回新 map。
func captureReplayHeaders(header http.Header) map[string]string {
	// 新建 map 复制白名单头，切断与上游 Header 的引用，保证快照可安全持久化。
	out := make(map[string]string)
	// 固定白名单只保留四个可安全重放且对客户端有意义的头；Set-Cookie、Server、Date、CORS、
	// 请求 ID 与 hop-by-hop 头绝不落库，避免泄露上游凭据/环境信息或被陈旧头污染。
	for _, name := range []string{"Cache-Control", "Content-Disposition", "ETag", "Last-Modified"} {
		if values := header.Values(name); len(values) > 0 {
			value := strings.Join(values, ", ")
			if len(value) <= maxReplayHeaderJSON {
				// 同名多值合并为逗号分隔字符串，超长值整项跳过而非截断，避免损坏 ETag/缓存语义并限制体积。
				out[name] = value
			}
		}
	}
	return out
}
