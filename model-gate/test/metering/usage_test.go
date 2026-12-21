// usage_test.go 验证 Metering 拥有的调用生命周期：Pending 创建、
// 指纹幂等、有界重放、租约续期/过期回收，
// 以及数据库状态不确定时的失败关闭行为。
package metering_test

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"strings"
	"testing"
	"time"

	"github.com/coustea/ModelGate/internal/metering"
	"github.com/coustea/ModelGate/internal/model"
	"github.com/coustea/ModelGate/internal/repository/mysql"
	"go.uber.org/zap"
	"gorm.io/driver/sqlite"
	"gorm.io/gorm"
	gormlogger "gorm.io/gorm/logger"
)

// openMeteringDB 为单个测试创建关闭日志的 SQLite 共享内存数据库，
// 执行 MySQL 仓储迁移并确保测试结束时关闭底层连接。
// 测试名经字符替换后作为独立 DSN，避免不同测试共享内存库状态。
func openMeteringDB(t *testing.T) *gorm.DB {
	// 将测试名中的路径分隔符、空格与连字符替换为下划线，生成合法且隔离的内存库名。
	t.Helper()
	dsn := "file:" + strings.NewReplacer("/", "_", " ", "_", "-", "_").Replace(t.Name()) + "?mode=memory&cache=shared"
	// 静默 GORM 日志并开启错误翻译，使唯一键冲突映射为 ErrDuplicatedKey 供仓储识别。
	db, err := gorm.Open(sqlite.Open(dsn), &gorm.Config{Logger: gormlogger.Default.LogMode(gormlogger.Silent), TranslateError: true})
	if err != nil {
		t.Fatal(err)
	}
	// 获取底层连接以限制连接数并注册测试清理。
	sqlDB, err := db.DB()
	if err != nil {
		t.Fatal(err)
	}
	// 共享内存库只保留在唯一连接上，防止连接池切换连接时丢失表结构或未提交数据。
	sqlDB.SetMaxOpenConns(1)
	t.Cleanup(func() { _ = sqlDB.Close() })
	// 复用生产 MySQL 仓储迁移，保证测试库表结构与唯一约束和真实模型一致。
	if err := mysql.Migrate(db); err != nil {
		t.Fatal(err)
	}
	return db
}

// newRecorder 构造基于内存 SQLite 仓储的 UsageRecorder：
// 缩短租期到 2 秒并把重放正文上限收紧到 256 字节，便于快速覆盖心跳与有界重放。
func newRecorder(t *testing.T) (*metering.UsageRecorder, *gorm.DB) {
	t.Helper()
	// 注入真实仓储实现而非 mock，使状态迁移与条件更新走完整 SQL 路径。
	db := openMeteringDB(t)
	recorder, err := metering.NewUsageRecorder(mysql.NewUsageRepository(db), time.Second, zap.NewNop())
	if err != nil {
		t.Fatal(err)
	}
	// 缩短租期避免等待默认 30 秒，收紧重放上限便于用少量字节构造超限响应。
	recorder.LeaseDuration = 2 * time.Second
	recorder.MaxReplayBody = 256
	return recorder, db
}

// requestBody 生成带单数字 seed 的合法 JSON 请求体，
// 用于构造内容一致或不同的调用正文以验证请求指纹。
func requestBody(seed int) []byte {
	// seed 经 '0'+seed 写入单个数字字符，调用方只能传入 0-9，保证生成可解码 JSON。
	return []byte(`{"model":"m","seed":` + string(rune('0'+seed)) + `,"messages":[{"role":"user","content":"hi"}]}`)
}

// callRequest 构造带固定 Run、Request、用户与模型来源字段的单次调用请求，
// 透传 API Key、Call-ID 与正文，供用例只聚焦作用域隔离和幂等语义。
func callRequest(apiKeyID int64, callID string, body []byte) metering.CallRequest {
	// 统一填充固定关联与来源字段，使各用例仅通过 APIKeyID、CallID 和正文制造差异。
	return metering.CallRequest{
		RunID: "run-1", CallID: callID, RequestID: "req-1", UserID: "user-1",
		APIKeyID: apiKeyID, Model: "m", Provider: "p", Body: body,
	}
}

// providerUsage 返回来自供应商的合法基线计量结果：
// 总量等于输入加输出，缓存与推理 Token 均在对应上限内，用于完成调用时持久化断言。
func providerUsage() metering.UsageResult {
	// 15 = 10 + 5 且 2 <= 10、1 <= 5，满足 validateUsageResult 的计量不变量。
	return metering.UsageResult{
		InputTokens: 10, OutputTokens: 5, TotalTokens: 15, CachedTokens: 2, ReasoningTokens: 1,
		UsageSource: model.UsageSourceProvider,
	}
}

// TestCallLifecycleIdempotencyAndReplay 验证完整调用生命周期：
// pending 登记及重复/不同正文冲突、completed 非流式响应重放、
// 跨 API Key 隔离、无 Call-ID 不去重、流式完成不重放，
// 以及 unknown 终态持续阻止同一 Call-ID 重新执行。
func TestCallLifecycleIdempotencyAndReplay(t *testing.T) {
	recorder, db := newRecorder(t)
	ctx := context.Background()
	body := requestBody(1)

	// 首次 BeginCall 是正常路径：应登记 pending 并返回可操作的调用句柄，而非重放。
	begin, err := recorder.BeginCall(ctx, callRequest(1, "call-1", body))
	if err != nil || begin.Call == nil || begin.Replay != nil {
		// 首次调用不得失败、返回空句柄或重放结果，否则后续生命周期断言失去基线。
		t.Fatalf("begin failed: %+v %v", begin, err)
	}
	// 回读数据库确认 pending 行已经落库，并带有租约截止时间与请求指纹。
	var pending model.UsageRecord
	if err := db.Where("call_id = ?", "call-1").First(&pending).Error; err != nil {
		t.Fatal(err)
	}
	if pending.Status != model.UsageStatusPending || pending.LeaseExpiresAt == nil || pending.RequestHash == "" {
		// pending 状态、非空租约与指纹是幂等判定和过期回收依赖的持久化契约。
		t.Fatalf("pending row not registered correctly: %+v", pending)
	}

	// Pending 期间的重复请求必须冲突，不能触发第二次上游调用。
	if _, err := recorder.BeginCall(ctx, callRequest(1, "call-1", body)); !isConflict(err) {
		t.Fatalf("pending duplicate should be a CallConflict, got %v", err)
	}
	// 同一 Call-ID 携带不同正文时必须按指纹冲突拒绝，防止把新请求误认为原调用。
	if _, err := recorder.BeginCall(ctx, callRequest(1, "call-1", requestBody(2))); !isConflict(err) || !strings.Contains(err.Error(), "different request") {
		t.Fatalf("changed request should conflict, got %v", err)
	}

	// 构造 201 的非流式成功响应，验证重放保留原始状态码、响应头与正文而非默认 200。
	response := &model.ReplayResponse{
		Status:      201,
		ContentType: "application/json; charset=utf-8",
		Headers:     map[string]string{"Cache-Control": "max-age=7"},
		Body:        `{"ok":true}`,
	}
	// 提交 provider Usage 与重放响应，应原子地把 pending 更新为 completed。
	if err := recorder.CompleteCall(ctx, begin.Call, metering.Completion{Usage: providerUsage(), Response: response}); err != nil {
		t.Fatal(err)
	}
	// 回读 completed 行核对终态、重放快照、推理 Token 与已释放的租约字段。
	var completed model.UsageRecord
	if err := db.Where("call_id = ?", "call-1").First(&completed).Error; err != nil {
		t.Fatal(err)
	}
	if completed.Status != model.UsageStatusCompleted || completed.Replay == nil ||
		completed.Replay.Status != 201 || completed.Replay.Body != `{"ok":true}` ||
		completed.Replay.Headers["Cache-Control"] != "max-age=7" ||
		completed.ReasoningTokens != 1 || completed.LeaseExpiresAt != nil {
		// 重放状态/正文/响应头、reasoning_tokens 或租约释放任一缺失都会破坏重放或回收语义。
		t.Fatalf("completed row mismatch: %+v", completed)
	}

	// 相同 API Key、Call-ID 与正文再次提交，应直接返回重放指令而不是新调用句柄。
	replayResult, err := recorder.BeginCall(ctx, callRequest(1, "call-1", body))
	if err != nil || replayResult.Replay == nil || replayResult.Call != nil {
		// 重放路径不得返回新 Call，否则调用方可能再次转发上游。
		t.Fatalf("expected replay result: %+v %v", replayResult, err)
	}
	if replayResult.Replay.Status != 201 || replayResult.Replay.Body != `{"ok":true}` ||
		replayResult.Replay.Headers["Cache-Control"] != "max-age=7" {
		// 回放响应必须保留原始状态码、正文与自定义响应头，证明持久化序列化无损。
		t.Fatalf("replay metadata lost: %+v", replayResult.Replay)
	}

	// 不同 API Key 下的相同 call ID 相互独立。
	other, err := recorder.BeginCall(ctx, callRequest(2, "call-1", body))
	if err != nil || other.Call == nil {
		// 唯一约束按 (api_key_id, call_id) 隔离，另一 API Key 应新建成功调用而非重放或冲突。
		t.Fatalf("cross-key call should be independent: %+v %v", other, err)
	}
	// 将这条独立调用终结为 unknown，避免残留 pending 记录干扰后续查询与回收。
	if err := recorder.MarkUnknown(ctx, other.Call); err != nil {
		t.Fatal(err)
	}

	// 无 Call-ID：无指纹、无冲突、不保存重放正文。
	noCall, err := recorder.BeginCall(ctx, callRequest(1, "", body))
	if err != nil || noCall.Call == nil {
		// 空 Call-ID 不参与幂等，必须直接创建普通调用句柄；错误或空句柄表示登记失败。
		t.Fatal(err)
	}
	// 无 Call-ID 的调用仍需正常完成计量，供 Run 汇总使用。
	if err := recorder.CompleteCall(ctx, noCall.Call, metering.Completion{Usage: providerUsage(), Response: response}); err != nil {
		t.Fatal(err)
	}
	// 以 call_id IS NULL 定位匿名记录，验证它保留完成态但没有指纹与重放快照。
	var anonymous model.UsageRecord
	if err := db.Where("call_id IS NULL").Order("id DESC").First(&anonymous).Error; err != nil {
		t.Fatal(err)
	}
	if anonymous.Status != model.UsageStatusCompleted || anonymous.Replay != nil ||
		anonymous.RequestHash != "" {
		// 若写入指纹或重放正文会破坏无 Call-ID 调用的不可去重契约并浪费存储。
		t.Fatalf("call without id must not store replay data: %+v", anonymous)
	}
	if again, err := recorder.BeginCall(ctx, callRequest(1, "", body)); err != nil || again.Call == nil || again.Replay != nil {
		// 相同正文再次提交也必须创建新句柄，不能命中重放或发生冲突。
		t.Fatalf("no-Call-ID calls must not be deduplicated: %+v %v", again, err)
	} else if err := recorder.MarkUnknown(ctx, again.Call); err != nil {
		// 立即终结第二个匿名调用，避免未释放句柄的心跳干扰测试收尾。
		t.Fatal(err)
	}

	// 已完成的流式调用永不可重放。
	// 构造 Streaming=true 的调用，验证再次提交按 streaming 冲突、不返回重放。
	streamBody := requestBody(3)
	stream, err := recorder.BeginCall(ctx, metering.CallRequest{
		RunID: "run-stream", CallID: "stream-1", RequestID: "req-stream", UserID: "user-1",
		APIKeyID: 1, Model: "m", Provider: "p", Streaming: true, Body: streamBody,
	})
	if err != nil {
		t.Fatal(err)
	}
	// 流式调用携带 Response 完成，覆盖随后同一 Call-ID 的冲突语义。
	if err := recorder.CompleteCall(ctx, stream.Call, metering.Completion{Usage: providerUsage(), Response: response}); err != nil {
		t.Fatal(err)
	}
	// 同一流式 Call-ID 完成后再次提交，必须返回包含 streaming 的冲突而不是重放。
	if _, err := recorder.BeginCall(ctx, metering.CallRequest{
		RunID: "run-stream", CallID: "stream-1", RequestID: "req-stream", UserID: "user-1",
		APIKeyID: 1, Model: "m", Provider: "p", Streaming: true, Body: streamBody,
	}); !isConflict(err) || !strings.Contains(err.Error(), "streaming") {
		t.Fatalf("completed stream must conflict without replay, got %v", err)
	}

	// unknown 是终态：Token 虽清零且来源标为 unknown，但必须阻止同一 Call-ID 被当作未执行而重试。
	unknown, err := recorder.BeginCall(ctx, callRequest(1, "unknown-1", requestBody(4)))
	if err != nil {
		t.Fatal(err)
	}
	// MarkUnknown 应立即释放租约并写入未知终态，模拟上游结果不可知的失败路径。
	if err := recorder.MarkUnknown(ctx, unknown.Call); err != nil {
		t.Fatal(err)
	}
	// 回读确认未知终态字段：状态与来源为 unknown、Token 清零且不保留重放快照。
	var unknownRow model.UsageRecord
	if err := db.Where("call_id = ?", "unknown-1").First(&unknownRow).Error; err != nil {
		t.Fatal(err)
	}
	if unknownRow.Status != model.UsageStatusUnknown || unknownRow.UsageSource != model.UsageSourceUnknown ||
		unknownRow.InputTokens != 0 || unknownRow.OutputTokens != 0 || unknownRow.Replay != nil {
		// unknown 行须保持零 Token 且不保留重放快照，这是未知终态的持久化语义不变量。
		t.Fatalf("unknown final state mismatch: %+v", unknownRow)
	}
	// 同一 Call-ID 再次提交必须返回包含 "without usage" 的冲突，防止重试放大未知消耗。
	if _, err := recorder.BeginCall(ctx, callRequest(1, "unknown-1", requestBody(4))); !isConflict(err) || !strings.Contains(err.Error(), "without usage") {
		t.Fatalf("unknown call ID must block re-execution, got %v", err)
	}
}

// TestRecorderBoundedReplay 验证超过 MaxReplayBody 的响应正文仍能完成计量，
// 但不会持久化重放快照，且同一 Call-ID 不会被再次执行。
func TestRecorderBoundedReplay(t *testing.T) {
	recorder, db := newRecorder(t)
	body := requestBody(1)
	// 先登记带 Call-ID 的非流式调用，作为有界重放检查的基线。
	begin, err := recorder.BeginCall(context.Background(), callRequest(1, "big-1", body))
	if err != nil {
		t.Fatal(err)
	}
	// 正文长度刻意超过 MaxReplayBody 100 字节，强制进入不保存重放快照的分支。
	big := bytes.Repeat([]byte("x"), recorder.MaxReplayBody+100)
	// 超大正文不应导致完成失败：Usage 持久化与响应快照存储必须相互独立。
	if err := recorder.CompleteCall(context.Background(), begin.Call, metering.Completion{
		Usage: providerUsage(),
		Response: &model.ReplayResponse{
			Status: 200, ContentType: "application/json", Headers: map[string]string{}, Body: string(big),
		},
	}); err != nil {
		t.Fatal(err)
	}
	// 回读 completed 行，确认计量完整保留但重放正文未落库。
	var row model.UsageRecord
	if err := db.Where("call_id = ?", "big-1").First(&row).Error; err != nil {
		t.Fatal(err)
	}
	if row.Status != model.UsageStatusCompleted || row.Replay != nil ||
		row.InputTokens != 10 || row.OutputTokens != 5 || row.TotalTokens != 15 {
		// 若保存 Replay 会突破 MaxReplayBody 上限并放大数据库存储；若丢 Token 则计量结果不完整。
		t.Fatalf("oversized response must complete usage but not store body: %+v", row)
	}
	// 已完成但无重放快照的调用无法返回成功响应，重提必须冲突而不是再次执行上游。
	if _, err := recorder.BeginCall(context.Background(), callRequest(1, "big-1", body)); !isConflict(err) {
		t.Fatalf("oversized completed call must not be re-executed, got %v", err)
	}
}

// TestRecorderStorageFailuresAreNotConflicts 验证数据库故障不得被误判为幂等冲突：
// pending 写入失败与既有记录读取失败都必须返回普通错误，供上层失败关闭为 503。
func TestRecorderStorageFailuresAreNotConflicts(t *testing.T) {
	t.Run("pending insert failure", func(t *testing.T) {
		recorder, db := newRecorder(t)
		// 通过 GORM Create 回调对 usage_records 注入连接拒绝错误，精确模拟写入故障。
		if err := db.Callback().Create().Before("gorm:create").Register("test_fail_usage_create", func(tx *gorm.DB) {
			// 仅在目标表触发注入，避免影响迁移或无关表操作；空 Statement 时跳过。
			if tx.Statement != nil && tx.Statement.Table == "usage_records" {
				tx.AddError(errors.New("connection refused"))
			}
		}); err != nil {
			t.Fatal(err)
		}
		_, err := recorder.BeginCall(context.Background(), callRequest(1, "fail-1", requestBody(1)))
		if err == nil || isConflict(err) {
			// 放行会启动无记录的调用，冲突则会把存储故障错误映射为 409；两者都违反失败关闭。
			t.Fatalf("insert failure must be an ordinary (non-conflict) error: %v", err)
		}
	})
	t.Run("existing call lookup failure", func(t *testing.T) {
		recorder, db := newRecorder(t)
		ctx := context.Background()
		body := requestBody(1)
		// 先创建并终结一条 unknown 调用，确保再次提交进入唯一键冲突后的查找分支。
		begin, err := recorder.BeginCall(ctx, callRequest(1, "lookup-fail", body))
		if err != nil {
			t.Fatal(err)
		}
		if err := recorder.MarkUnknown(ctx, begin.Call); err != nil {
			t.Fatal(err)
		}
		// 注册 Query 回调让 usage_records 读取超时，模拟无法确认既有调用状态。
		if err := db.Callback().Query().Before("gorm:query").Register("test_fail_usage_query", func(tx *gorm.DB) {
			if tx.Statement != nil && tx.Statement.Table == "usage_records" {
				tx.AddError(errors.New("query timed out"))
			}
		}); err != nil {
			t.Fatal(err)
		}
		_, err = recorder.BeginCall(ctx, callRequest(1, "lookup-fail", body))
		if err == nil || isConflict(err) {
			// 无法读取既有状态时必须失败关闭且保持普通错误，绝不能当作确定性 409 或放行重试。
			t.Fatalf("unreadable existing state must fail closed, not become a 409: %v", err)
		}
	})
}

// TestRecorderLeaseRecoveryAndHeartbeat 验证短租期下活跃调用通过心跳持续续租而不被回收，
// 模拟进程崩溃遗留的过期 pending 记录则被回收为 unknown 并阻止同一 Call-ID 重执行。
func TestRecorderLeaseRecoveryAndHeartbeat(t *testing.T) {
	recorder, db := newRecorder(t)
	// 缩短租期到 80ms，使心跳间隔约 26ms，测试可在短时间内观察续租与过期回收。
	recorder.LeaseDuration = 80 * time.Millisecond
	ctx := context.Background()

	// 仍在活跃的调用会续租，回收程序不得将其标为 unknown。
	// 启动活跃调用并等待 250ms，覆盖多个心跳周期与一个完整租期。
	active, err := recorder.BeginCall(ctx, callRequest(1, "active-1", requestBody(1)))
	if err != nil {
		t.Fatal(err)
	}
	time.Sleep(250 * time.Millisecond)
	// 心跳已将活跃行租约续到未来，RecoverExpiredCalls 不得回收任何记录。
	if n, err := recorder.RecoverExpiredCalls(ctx); err != nil || n != 0 {
		t.Fatalf("active lease was recovered: n=%d err=%v", n, err)
	}
	// 回读确认该行仍为 pending、租约非空且晚于当前时间，证明心跳确实完成续期。
	var activeRow model.UsageRecord
	if err := db.Where("call_id = ?", "active-1").First(&activeRow).Error; err != nil {
		t.Fatal(err)
	}
	if activeRow.Status != model.UsageStatusPending || activeRow.LeaseExpiresAt == nil || !activeRow.LeaseExpiresAt.After(time.Now()) {
		t.Fatalf("active lease was not renewed: %+v", activeRow)
	}
	// 正常完成活跃调用以停止心跳，并确保后续回收只面对剩余的过期 pending 行。
	if err := recorder.CompleteCall(ctx, active.Call, metering.Completion{Usage: providerUsage()}); err != nil {
		t.Fatal(err)
	}

	// 模拟进程崩溃：持久化的 pending 租约已经过期。
	// 直接插入租约截止时间为过去一秒的 pending 行，绕过 BeginCall 心跳复现崩溃遗留状态。
	body := requestBody(2)
	callID := "crashed-1"
	expired := time.Now().UTC().Add(-time.Second)
	record := model.UsageRecord{
		RunID: "run-crash", CallID: &callID, RequestID: "req-crash", UserID: "user-1", APIKeyID: 1,
		Model: "m", Provider: "p", Status: model.UsageStatusPending, UsageSource: model.UsageSourceUnknown,
		RequestHash: testFingerprint(t, body), CreatedAt: time.Now().UTC(), UpdatedAt: time.Now().UTC(), LeaseExpiresAt: &expired,
	}
	// 将模拟崩溃行直接写入数据库，保证它没有活跃心跳可供续期。
	if err := db.Create(&record).Error; err != nil {
		t.Fatal(err)
	}
	// 回收应恰好命中这条过期 pending 行并返回 1；已完成行不得被再次计入。
	if n, err := recorder.RecoverExpiredCalls(ctx); err != nil || n != 1 {
		t.Fatalf("expired pending call was not recovered: n=%d err=%v", n, err)
	}
	// 回读过期行，确认状态与来源均为 unknown、Token 清零且租约已释放。
	var crashed model.UsageRecord
	if err := db.Where("call_id = ?", "crashed-1").First(&crashed).Error; err != nil {
		t.Fatal(err)
	}
	if crashed.Status != model.UsageStatusUnknown || crashed.UsageSource != model.UsageSourceUnknown ||
		crashed.InputTokens != 0 || crashed.LeaseExpiresAt != nil {
		// unknown 终态不得残留 Token 或租约，保持回收结果的持久化语义不变量。
		t.Fatalf("expired call should be unknown with no tokens: %+v", crashed)
	}
	// 回收后的 Call-ID 已属于 unknown 终态，再次提交必须冲突以阻止重新执行上游。
	if _, err := recorder.BeginCall(ctx, callRequest(1, "crashed-1", body)); !isConflict(err) {
		t.Fatalf("expired pending call ID must conflict after recovery, got %v", err)
	}

}

// TestRecorderLeaseLossCancelsRequestContext 验证存储不可用导致租约无法续期时，
// 记录器会取消派生给模型请求的上下文，从而中止无法再安全记录的上游生成。
func TestRecorderLeaseLossCancelsRequestContext(t *testing.T) {
	db := openMeteringDB(t)
	// 独立构造记录器以直接注入内存库并控制底层连接的关闭时机。
	recorder, err := metering.NewUsageRecorder(mysql.NewUsageRepository(db), time.Second, zap.NewNop())
	if err != nil {
		t.Fatal(err)
	}
	// 80ms 租期对应约 26ms 心跳周期，让测试能在 2 秒宽限内可靠观察到续租失败后的取消。
	recorder.LeaseDuration = 80 * time.Millisecond
	ctx := context.Background()
	// 创建带 Call-ID 的调用并保留句柄，后续监听其 Context 的取消信号。
	begin, err := recorder.BeginCall(ctx, callRequest(1, "lease-loss", requestBody(4)))
	if err != nil {
		t.Fatal(err)
	}
	// 取出底层连接以便主动关闭，使心跳续租持续失败且无法再写入数据库。
	sqlDB, err := db.DB()
	if err != nil {
		t.Fatal(err)
	}
	// 模拟模型生成期间存储不可用：
	// 心跳无法续租，必须取消派生的请求上下文。
	_ = sqlDB.Close()
	// 在 2 秒内等待派生上下文结束；超时说明租约丢失后上游请求仍会继续运行。
	select {
	case <-begin.Call.Context().Done():
		// 心跳发现租约截止时间已过且续租失败，应取消 call.Context() 触发此分支。
	case <-time.After(2 * time.Second):
		t.Fatal("lost lease did not cancel the derived request context")
	}
}

// testFingerprint 按与生产 canonicalRequest 相同的规则计算请求体 SHA-256 指纹：
// 保留数字字面量、对键排序并拒绝尾随数据，供手工构造持久化记录时复用。
func testFingerprint(t *testing.T, raw []byte) string {
	t.Helper()
	decoder := json.NewDecoder(bytes.NewReader(raw))
	// 启用 UseNumber 避免数字转成 float64，保留原始数字字面量以确保规范 JSON 稳定。
	decoder.UseNumber()
	var value any
	// 解码首个 JSON 值，非法正文会令测试输入构造错误直接暴露。
	if err := decoder.Decode(&value); err != nil {
		t.Fatal(err)
	}
	// 第二次解码必须立即遇到 EOF，拒绝多个顶层 JSON 值导致的指纹歧义。
	if err := decoder.Decode(new(any)); !errors.Is(err, io.EOF) {
		t.Fatal("unexpected trailing data")
	}
	// json.Marshal 对 map 键排序并保留 json.Number 文本，得到跨环境一致的规范字节。
	canonical, err := json.Marshal(value)
	if err != nil {
		t.Fatal(err)
	}
	// 使用 SHA-256 小写十六进制摘要，与 metering.requestFingerprint 的持久化格式一致。
	digest := sha256.Sum256(canonical)
	return hex.EncodeToString(digest[:])
}

// isConflict 判断错误链中是否包含 *metering.CallConflict，
// 用于区分确定性幂等冲突与普通存储错误。
func isConflict(err error) bool {
	var conflict *metering.CallConflict
	// errors.As 遍历包装链，确保经 fmt.Errorf("%w") 包装的冲突仍可被识别。
	return errors.As(err, &conflict)
}
