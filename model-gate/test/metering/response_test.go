// response_test.go 验证 ResponseWriter 与非流式结算的失败策略：租约丢失返回 503 并落 unknown、
// 上游无响应或中途断流返回 502 且恢复网关基线头、缓冲超限完整透传、completed 写库失败走 unknown 兜底。
package metering_test

import (
	"context"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/coustea/ModelGate/internal/metering"
	"github.com/coustea/ModelGate/internal/model"
	"github.com/coustea/ModelGate/internal/repository"
	"github.com/coustea/ModelGate/internal/repository/mysql"
	"go.uber.org/zap"
	"go.uber.org/zap/zaptest/observer"
)

// failingRenewStore 嵌入真实仓储，仅覆盖 UpdateLease 使其持续失败，用来驱动租约到期并取消调用上下文。
type failingRenewStore struct {
	repository.UsageStore
}

// UpdateLease 始终返回续租失败错误，其余仓储方法仍委托真实实现供 unknown 落库等路径使用。
func (failingRenewStore) UpdateLease(
	context.Context, int64, model.UsageScope, time.Time, time.Time,
) (bool, error) {
	return false, errors.New("lease renew failed")
}

// failingCompleteStore 只让 completed 更新失败，保留真实仓储处理 unknown 兜底写入。
type failingCompleteStore struct {
	repository.UsageStore
}

// UpdatePendingAsCompleted 注入 completed 写库失败，迫使结算走 MarkUnknown 兜底路径。
func (failingCompleteStore) UpdatePendingAsCompleted(
	context.Context, int64, model.UsageScope, model.CompletionUpdate,
) (bool, error) {
	return false, errors.New("injected completion failure")
}

// failingReadBody 先返回前缀字节，再以非 EOF 错误模拟上游中途断流。
type failingReadBody struct {
	data []byte
	err  error
}

// Read 先按 p 大小吐出 data 前缀，耗尽后再返回配置的非 EOF 错误，模拟上游中途断流。
func (b *failingReadBody) Read(p []byte) (int, error) {
	if len(b.data) > 0 {
		// 仍有前缀数据时只返回字节，不提前暴露错误，贴近真实连接读行为。
		n := copy(p, b.data)
		b.data = b.data[n:]
		return n, nil
	}
	// 前缀耗尽后返回预设错误，供 ResponseWriter 记录 readErr 并判定传输未完整结束。
	return 0, b.err
}

// Close 为空实现，满足 io.ReadCloser 契约且不改变读取结果。
func (b *failingReadBody) Close() error { return nil }

// newSettlement 构造测试用 CallSettlement：固定上下文事实（4/512/1024）与静默日志，
// 让响应写出器不依赖真实预算计算，也便于用例替换 Log 捕获结算日志。
func newSettlement(
	t *testing.T,
	recorder *metering.UsageRecorder,
	call *metering.Call,
) *metering.CallSettlement {
	t.Helper()
	// RequestCtx 与 Meta 提供最小日志/结算依赖；Facts 固定输入 4、预算 512、窗口 1024。
	return &metering.CallSettlement{
		RequestCtx: context.Background(),
		Call:       call,
		Facts:      metering.ContextFacts{InputTokens: 4, InputBudget: 512, ContextWindow: 1024},
		Recorder:   recorder,
		Meta:       metering.CallMetadata{Model: "m", Provider: "p"},
		Log:        zap.NewNop(),
	}
}

// TestResponseWriterLeaseLossReturns503 验证已缓冲的上游 200 响应遇到租约丢失时，
// Finish 必须向仍等待的客户端返回 503 并把调用持久化为 unknown，而不是提交 200。
func TestResponseWriterLeaseLossReturns503(t *testing.T) {
	// 独立内存 SQLite 库验证真实仓储落库结果。
	db := openMeteringDB(t)
	// 注入续租永远失败的仓储，其余落库仍走真实 UsageRepository。
	recorder, err := metering.NewUsageRecorder(
		failingRenewStore{mysql.NewUsageRepository(db)}, time.Second, zap.NewNop(),
	)
	if err != nil {
		t.Fatal(err)
	}
	// 缩短租期让心跳失败在测试时限内过期并取消调用上下文。
	recorder.LeaseDuration = 30 * time.Millisecond
	// 登记 pending 调用，取得其租约上下文与调用句柄。
	begin, err := recorder.BeginCall(context.Background(), callRequest(1, "lease-loss-response", requestBody(1)))
	if err != nil {
		t.Fatal(err)
	}
	// 等待租约到期自动取消调用上下文；超时说明心跳未在截止时间后停止生成。
	select {
	case <-begin.Call.Context().Done():
	case <-time.After(2 * time.Second):
		t.Fatal("lease loss did not cancel the call context")
	}

	// 用非流式写出器包装记录器，上游准备返回缓冲 JSON。
	rec := httptest.NewRecorder()
	writer := metering.NewResponseWriter(rec, newSettlement(t, recorder, begin.Call), false)
	// 模拟上游 200 JSON 响应；缓冲模式下响应头和正文暂不提交给客户端。
	writer.Header().Set("Content-Type", "application/json")
	writer.WriteHeader(http.StatusOK)
	// 正文仅写入缓冲，等待 Finish 根据租约状态决定最终响应。
	_, _ = writer.Write([]byte(`{"choices":[]}`))
	// 租约已丢失，Finish 应写 503 而不是提交缓冲的 200。
	writer.Finish()

	// 客户端仍在线时返回 503，避免提交看起来成功的 200 响应。
	if rec.Code != http.StatusServiceUnavailable {
		t.Fatalf("lease loss should return 503, got %d %s", rec.Code, rec.Body.String())
	}
	// 校验持久化终态为 unknown，而非保留 pending 或写入零消耗 completed。
	var row model.UsageRecord
	if err := db.Where("user_id = ? AND api_key_id = ?", "user-1", 1).First(&row).Error; err != nil {
		t.Fatal(err)
	}
	// 租约丢失说明 Usage 无法可靠记录，必须落 unknown 终态。
	if row.Status != model.UsageStatusUnknown {
		t.Fatalf("lease loss must persist unknown, got %s", row.Status)
	}
}

// TestResponseWriterLeaseLossWithoutResponseReturns503 验证租约丢失后上游尚未写出响应头时，
// 客户端仍在线则返回 503 而不是让 net/http 隐式提交 200 空响应。
func TestResponseWriterLeaseLossWithoutResponseReturns503(t *testing.T) {
	// 独立内存库与持续续租失败的仓储，驱动真实租约过期路径。
	db := openMeteringDB(t)
	recorder, err := metering.NewUsageRecorder(
		failingRenewStore{mysql.NewUsageRepository(db)}, time.Second, zap.NewNop(),
	)
	if err != nil {
		t.Fatal(err)
	}
	// 短租期确保心跳无法续租后在测试时限内取消调用上下文。
	recorder.LeaseDuration = 30 * time.Millisecond
	begin, err := recorder.BeginCall(context.Background(), callRequest(1, "lease-loss-no-header", requestBody(1)))
	if err != nil {
		t.Fatal(err)
	}
	// 等待租约丢失触发上下文取消，超时即心跳协调失效。
	select {
	case <-begin.Call.Context().Done():
	case <-time.After(2 * time.Second):
		t.Fatal("lease loss did not cancel the call context")
	}

	// 写出器从未收到 WriteHeader/Write，模拟上游尚未写出响应头时租约已丢失。
	rec := httptest.NewRecorder()
	writer := metering.NewResponseWriter(rec, newSettlement(t, recorder, begin.Call), false)
	// 无响应头路径必须显式提交 503 错误体，不能让 net/http 隐式提交空 200。
	writer.Finish()

	// 状态码与错误文案共同确认是租约不可用的 503，而非普通上游 502。
	if rec.Code != http.StatusServiceUnavailable || !strings.Contains(rec.Body.String(), "usage state unavailable") {
		t.Fatalf("lease loss before headers should return 503, got %d %s", rec.Code, rec.Body.String())
	}
	// 校验数据库记录已从 pending 转为 unknown 终态。
	var row model.UsageRecord
	if err := db.Where("user_id = ? AND api_key_id = ?", "user-1", 1).First(&row).Error; err != nil {
		t.Fatal(err)
	}
	// 未收到任何上游响应时不得残留 pending 或伪造 completed。
	if row.Status != model.UsageStatusUnknown {
		t.Fatalf("lease loss must persist unknown, got %s", row.Status)
	}
}

// TestResponseWriterNoResponseHealthyLeaseReturns502 验证上游未写出任何响应时，
// 健康租约返回 502 而不是误报为租约失效的 503，并把调用记为 unknown。
func TestResponseWriterNoResponseHealthyLeaseReturns502(t *testing.T) {
	// 健康租约且启用默认测试配置，用于区分租约丢失与普通上游空响应。
	recorder, db := newRecorder(t)
	// 登记 pending 调用并取得健康租约上下文。
	begin, err := recorder.BeginCall(context.Background(), callRequest(1, "no-response-healthy", requestBody(1)))
	if err != nil {
		t.Fatal(err)
	}
	// 写出器未收到任何上游响应即 Finish，触发无响应错误路径。
	rec := httptest.NewRecorder()
	writer := metering.NewResponseWriter(rec, newSettlement(t, recorder, begin.Call), false)
	writer.Finish()

	// 精确匹配完整错误体：健康租约必须是 502 upstream_error，不能误报 503 usage state unavailable。
	const want = `{"error":{"message":"upstream returned no response","type":"upstream_error"}}`
	// 状态码与完整错误体共同防止健康租约空响应被误判为租约失效。
	if rec.Code != http.StatusBadGateway || rec.Body.String() != want {
		t.Fatalf("empty upstream response: want 502 %s, got %d %s", want, rec.Code, rec.Body.String())
	}
	// 按调用 ID 校验持久化终态，不依赖列表顺序。
	var row model.UsageRecord
	if err := db.Where("call_id = ?", "no-response-healthy").First(&row).Error; err != nil {
		t.Fatal(err)
	}
	// 空响应按 unknown 落库且 usage_source=unknown，不伪造估算用量。
	if row.Status != model.UsageStatusUnknown || row.UsageSource != model.UsageSourceUnknown {
		t.Fatalf("empty upstream response must persist unknown, got %+v", row)
	}
}

// TestResponseWriterBufferLimitPassthroughMarksUnknown 验证超过缓冲上限的响应完整透传并记为 unknown。
func TestResponseWriterBufferLimitPassthroughMarksUnknown(t *testing.T) {
	// 健康租约配合测试记录器，本用例只关注缓冲上限而非租约失效。
	recorder, db := newRecorder(t)
	// 登记 pending 调用。
	begin, err := recorder.BeginCall(context.Background(), callRequest(1, "buffer-limit", requestBody(1)))
	if err != nil {
		t.Fatal(err)
	}
	// 上游 200 JSON 响应；缓冲模式先暂存等待 Usage 归一化。
	rec := httptest.NewRecorder()
	writer := metering.NewResponseWriter(rec, newSettlement(t, recorder, begin.Call), false)
	writer.Header().Set("Content-Type", "application/json")
	writer.WriteHeader(http.StatusOK)
	// 正文超过 maxBufferedResponseBytes(8MiB)，首次 Write 即触发缓冲溢出透传。
	payload := `{"data":"` + strings.Repeat("x", 8<<20) + `"}`
	// 透传 Write 不应报错，超大正文必须继续写给客户端。
	if _, err := writer.Write([]byte(payload)); err != nil {
		t.Fatal(err)
	}
	// 透传模式无法解析 Usage，Finish 必须把调用标为 unknown。
	writer.Finish()

	// 客户端收到状态与原始正文均不变，超大响应不能被截断或改写。
	if rec.Code != http.StatusOK || rec.Body.String() != payload {
		t.Fatalf("oversized response must pass through unchanged, status=%d len=%d", rec.Code, rec.Body.Len())
	}
	// 校验持久化终态为 unknown。
	var row model.UsageRecord
	if err := db.Where("user_id = ? AND api_key_id = ?", "user-1", 1).First(&row).Error; err != nil {
		t.Fatal(err)
	}
	// 大响应无法可靠解析 Usage，必须标记 unknown 而非按零消耗 completed。
	if row.Status != model.UsageStatusUnknown {
		t.Fatalf("oversized response must mark unknown, got %s", row.Status)
	}
}

// TestResponseWriterInterruptedHealthyLeaseReturns502AndRestoresHeaders 验证真实上游中途断流时，
// 健康租约返回 502 而不是 503，丢弃上游 2xx 响应头，并保留网关基线响应头。
func TestResponseWriterInterruptedHealthyLeaseReturns502AndRestoresHeaders(t *testing.T) {
	// 健康租约，确保中断响应走 502 而非租约失效的 503。
	recorder, db := newRecorder(t)
	// 登记 pending 调用。
	begin, err := recorder.BeginCall(context.Background(), callRequest(1, "healthy-truncated", requestBody(1)))
	if err != nil {
		t.Fatal(err)
	}
	// 构造前在底层记录器预置网关基线头；NewResponseWriter 会快照它们供错误路径恢复。
	rec := httptest.NewRecorder()
	rec.Header().Set("X-Request-ID", "gateway-request-id")
	rec.Header().Set("Access-Control-Allow-Origin", "*")
	rec.Header().Set("X-Run-ID", "run-healthy-truncated")
	// 用非流式写出器拦截上游响应。
	writer := metering.NewResponseWriter(rec, newSettlement(t, recorder, begin.Call), false)
	// 模拟上游 2xx 带来的缓存、Cookie 与内部头，错误终态不得泄漏给客户端。
	writer.Header().Set("Content-Type", "application/json")
	writer.Header().Set("Cache-Control", "max-age=3600")
	writer.Header().Set("ETag", `"upstream-etag"`)
	writer.Header().Set("Set-Cookie", "upstream_session=secret")
	writer.Header().Set("X-Upstream", "must-not-leak")
	writer.Header().Set("X-ModelGate-Context", "must-not-leak")
	// 缓冲模式只记录 200 状态和候选头，暂不提交到底层。
	writer.WriteHeader(http.StatusOK)

	// 返回一小段前缀后抛出 io.ErrUnexpectedEOF，模拟真实上游中途断流。
	observed := writer.ObserveBody(&failingReadBody{
		data: []byte(`{"choices":[]}`),
		err:  io.ErrUnexpectedEOF,
	})
	// 模拟 ReverseProxy 复制循环：读出字节写入写出器，直到观察器将错误收敛。
	buf := make([]byte, 64)
	for {
		n, readErr := observed.Read(buf)
		if n > 0 {
			// 前缀字节正常写入缓冲，后续 Finish 失败时不会泄漏给客户端。
			if _, writeErr := writer.Write(buf[:n]); writeErr != nil {
				t.Fatal(writeErr)
			}
		}
		if readErr == nil {
			continue
		}
		// 缓冲模式把非 EOF 读错误收敛为 EOF，让 ReverseProxy 正常返回并交给 Finish 写 502。
		if !errors.Is(readErr, io.EOF) {
			t.Fatalf("buffer-mode read error = %v, want io.EOF", readErr)
		}
		break
	}
	// 非 EOF 且未读到 EOF，Finish 应判定中断并写 502。
	writer.Finish()

	// 健康租约中断必须返回 502 upstream_error，而非 503。
	const want = `{"error":{"message":"upstream response interrupted","type":"upstream_error"}}`
	if rec.Code != http.StatusBadGateway || rec.Body.String() != want {
		t.Fatalf("healthy lease interruption: want 502 %s, got %d %s", want, rec.Code, rec.Body.String())
	}
	// 网关基线头必须在错误响应中保留。
	header := rec.Header()
	for name, wantValue := range map[string]string{
		"X-Request-ID":                "gateway-request-id",
		"Access-Control-Allow-Origin": "*",
		"X-Run-ID":                    "run-healthy-truncated",
	} {
		if got := header.Get(name); got != wantValue {
			t.Fatalf("gateway baseline header %s = %q, want %q", name, got, wantValue)
		}
	}
	// 上游 2xx 响应头必须全部丢弃，防止 Cookie/缓存头污染错误响应。
	for _, name := range []string{"Cache-Control", "ETag", "Set-Cookie", "X-Upstream", "X-ModelGate-Context"} {
		if got := header.Get(name); got != "" {
			t.Fatalf("stale upstream header %s leaked on terminal error: %q", name, got)
		}
	}
	// 错误体由网关重新生成，Content-Type 应统一为 JSON UTF-8。
	if header.Get("Content-Type") != "application/json; charset=utf-8" {
		t.Fatalf("terminal error Content-Type = %q", header.Get("Content-Type"))
	}
	// 中断响应必须持久化为 unknown，不能按已结束计费。
	var row model.UsageRecord
	if err := db.Where("call_id = ?", "healthy-truncated").First(&row).Error; err != nil {
		t.Fatal(err)
	}
	// 状态与来源均为 unknown，避免部分正文被估算成完整用量。
	if row.Status != model.UsageStatusUnknown || row.UsageSource != model.UsageSourceUnknown {
		t.Fatalf("interrupted response must persist unknown, got %+v", row)
	}
}

// TestSettlementCompletionFailureMarksUnknownFallback 验证 completed 写库失败后立即走 unknown 兜底，
// 且已归一化的模型响应仍写出给客户端。
func TestSettlementCompletionFailureMarksUnknownFallback(t *testing.T) {
	// 独立内存库验证 completed 失败后 unknown 兜底确实落库。
	db := openMeteringDB(t)
	// observer 记录结算路径日志，用于断言失败只记录一次。
	core, logs := observer.New(zap.DebugLevel)
	// 仓储只在 UpdatePendingAsCompleted 注入失败，unknown 更新仍走真实数据库。
	recorder, err := metering.NewUsageRecorder(
		failingCompleteStore{mysql.NewUsageRepository(db)}, time.Second, zap.New(core),
	)
	if err != nil {
		t.Fatal(err)
	}
	// 登记 pending 调用。
	begin, err := recorder.BeginCall(context.Background(), callRequest(1, "completion-fallback", requestBody(1)))
	if err != nil {
		t.Fatal(err)
	}
	// 构造响应记录器与结算写出器；newSettlement 默认丢弃日志，这里替换为可观察 logger 捕获结算失败日志。
	rec := httptest.NewRecorder()
	settlement := newSettlement(t, recorder, begin.Call)
	settlement.Log = zap.New(core)
	// 模拟上游 200 JSON 响应并进入缓冲模式。
	writer := metering.NewResponseWriter(rec, settlement, false)
	writer.Header().Set("Content-Type", "application/json")
	writer.WriteHeader(http.StatusOK)
	// 合法完整响应：provider usage 可归一化，正常情况下应写 completed。
	body := `{"id":"x","choices":[{"message":{"role":"assistant","content":"ok"}}],"usage":{"prompt_tokens":10,"completion_tokens":4,"total_tokens":14}}`
	// 完整读取响应并复制到写出器，模拟 ReverseProxy 正常结束。
	observed := writer.ObserveBody(io.NopCloser(strings.NewReader(body)))
	data, err := io.ReadAll(observed)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := writer.Write(data); err != nil {
		t.Fatal(err)
	}
	// Finish 触发 completed 写库；注入失败后应降级 unknown 并仍写出模型响应。
	writer.Finish()

	// 持久化失败不能丢弃已拿到的模型响应，客户端仍应收到 200 与归一化后的 usage。
	if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"total_tokens":14`) {
		t.Fatalf("completion persistence failure must preserve model response: %d %s", rec.Code, rec.Body.String())
	}
	// 读取兜底后的数据库行，校验状态、来源与清零后的 Token。
	var row model.UsageRecord
	if err := db.Where("call_id = ?", "completion-fallback").First(&row).Error; err != nil {
		t.Fatal(err)
	}
	// completed 写入失败后立即 MarkUnknown，Token 不得残留、来源必须是 unknown。
	if row.Status != model.UsageStatusUnknown || row.UsageSource != model.UsageSourceUnknown ||
		row.InputTokens != 0 || row.OutputTokens != 0 || row.TotalTokens != 0 {
		t.Fatalf("completion failure fallback must persist unknown, got %+v", row)
	}
	// 失败路径应且仅应记录一次 persist usage failed，防止重复兜底或漏记。
	if entries := logs.FilterMessage("persist usage failed").All(); len(entries) != 1 {
		t.Fatalf("expected completion failure log, got %v", entries)
	}
}
