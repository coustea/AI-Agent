// usage_test.go exercises the Metering-owned call lifecycle: Pending creation,
// fingerprint idempotency, bounded replay, lease renewal/expiry recovery and the
// fail-closed behavior for uncertain database state.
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

	"github.com/coustea/ModelGate/internal/database"
	"github.com/coustea/ModelGate/internal/metering"
	"go.uber.org/zap"
	"gorm.io/driver/sqlite"
	"gorm.io/gorm"
	gormlogger "gorm.io/gorm/logger"
)

func openMeteringDB(t *testing.T) *gorm.DB {
	t.Helper()
	dsn := "file:" + strings.NewReplacer("/", "_", " ", "_", "-", "_").Replace(t.Name()) + "?mode=memory&cache=shared"
	db, err := gorm.Open(sqlite.Open(dsn), &gorm.Config{Logger: gormlogger.Default.LogMode(gormlogger.Silent)})
	if err != nil {
		t.Fatal(err)
	}
	sqlDB, err := db.DB()
	if err != nil {
		t.Fatal(err)
	}
	sqlDB.SetMaxOpenConns(1)
	t.Cleanup(func() { _ = sqlDB.Close() })
	if err := database.Migrate(db); err != nil {
		t.Fatal(err)
	}
	return db
}

func newRecorder(t *testing.T) (*metering.UsageRecorder, *gorm.DB) {
	t.Helper()
	db := openMeteringDB(t)
	return &metering.UsageRecorder{
		DB:            db,
		WriteTimeout:  time.Second,
		LeaseDuration: 2 * time.Second,
		MaxReplayBody: 256,
		Log:           zap.NewNop(),
	}, db
}

func requestBody(seed int) []byte {
	return []byte(`{"model":"m","seed":` + string(rune('0'+seed)) + `,"messages":[{"role":"user","content":"hi"}]}`)
}

func callRequest(apiKeyID int64, callID string, body []byte) metering.CallRequest {
	return metering.CallRequest{
		RunID: "run-1", CallID: callID, RequestID: "req-1", UserID: "user-1",
		APIKeyID: apiKeyID, Model: "m", Provider: "p", Body: body,
	}
}

func providerUsage() metering.UsageResult {
	return metering.UsageResult{
		InputTokens: 10, OutputTokens: 5, TotalTokens: 15, CachedTokens: 2, ReasoningTokens: 1,
		UsageSource: database.UsageSourceProvider,
	}
}

func TestCallLifecycleIdempotencyAndReplay(t *testing.T) {
	recorder, db := newRecorder(t)
	ctx := context.Background()
	body := requestBody(1)

	begin, err := recorder.BeginCall(ctx, callRequest(1, "call-1", body))
	if err != nil || begin.Call == nil || begin.Replay != nil {
		t.Fatalf("begin failed: %+v %v", begin, err)
	}
	var pending database.UsageRecord
	if err := db.Where("call_id = ?", "call-1").First(&pending).Error; err != nil {
		t.Fatal(err)
	}
	if pending.Status != database.UsageStatusPending || pending.LeaseExpiresAt == nil || pending.RequestHash == "" {
		t.Fatalf("pending row not registered correctly: %+v", pending)
	}

	// A concurrent duplicate during Pending must conflict without a second call.
	if _, err := recorder.BeginCall(ctx, callRequest(1, "call-1", body)); !isConflict(err) {
		t.Fatalf("pending duplicate should be a CallConflict, got %v", err)
	}
	if _, err := recorder.BeginCall(ctx, callRequest(1, "call-1", requestBody(2))); !isConflict(err) || !strings.Contains(err.Error(), "different request") {
		t.Fatalf("changed request should conflict, got %v", err)
	}

	response := &metering.CapturedResponse{
		Status:      201,
		ContentType: "application/json; charset=utf-8",
		Headers:     map[string]string{"Content-Type": "application/json; charset=utf-8", "Cache-Control": "max-age=7"},
		Body:        []byte(`{"ok":true}`),
	}
	if err := recorder.CompleteCall(ctx, begin.Call, metering.Completion{Usage: providerUsage(), Response: response}); err != nil {
		t.Fatal(err)
	}
	var completed database.UsageRecord
	if err := db.Where("call_id = ?", "call-1").First(&completed).Error; err != nil {
		t.Fatal(err)
	}
	if completed.Status != database.UsageStatusCompleted || !completed.Replayable ||
		completed.ResponseStatus != 201 || completed.ResponseBody != `{"ok":true}` ||
		completed.ResponseHeaders == "" || completed.ReasoningTokens != 1 || completed.LeaseExpiresAt != nil {
		t.Fatalf("completed row mismatch: %+v", completed)
	}

	replayResult, err := recorder.BeginCall(ctx, callRequest(1, "call-1", body))
	if err != nil || replayResult.Replay == nil || replayResult.Call != nil {
		t.Fatalf("expected replay result: %+v %v", replayResult, err)
	}
	if replayResult.Replay.Status != 201 || string(replayResult.Replay.Body) != `{"ok":true}` ||
		replayResult.Replay.Headers["Cache-Control"] != "max-age=7" {
		t.Fatalf("replay metadata lost: %+v", replayResult.Replay)
	}

	// Same call ID under a different API key is independent.
	other, err := recorder.BeginCall(ctx, callRequest(2, "call-1", body))
	if err != nil || other.Call == nil {
		t.Fatalf("cross-key call should be independent: %+v %v", other, err)
	}
	if err := recorder.MarkUnknown(ctx, other.Call); err != nil {
		t.Fatal(err)
	}

	// No Call-ID: no fingerprint, no conflict, no stored replay body.
	noCall, err := recorder.BeginCall(ctx, callRequest(1, "", body))
	if err != nil || noCall.Call == nil {
		t.Fatal(err)
	}
	if err := recorder.CompleteCall(ctx, noCall.Call, metering.Completion{Usage: providerUsage(), Response: response}); err != nil {
		t.Fatal(err)
	}
	var anonymous database.UsageRecord
	if err := db.Where("call_id IS NULL").Order("id DESC").First(&anonymous).Error; err != nil {
		t.Fatal(err)
	}
	if anonymous.Status != database.UsageStatusCompleted || anonymous.Replayable || anonymous.ResponseBody != "" ||
		anonymous.RequestHash != "" {
		t.Fatalf("call without id must not store replay data: %+v", anonymous)
	}
	if again, err := recorder.BeginCall(ctx, callRequest(1, "", body)); err != nil || again.Call == nil || again.Replay != nil {
		t.Fatalf("no-Call-ID calls must not be deduplicated: %+v %v", again, err)
	} else if err := recorder.MarkUnknown(ctx, again.Call); err != nil {
		t.Fatal(err)
	}

	// Completed streaming calls are never replayable.
	streamBody := requestBody(3)
	stream, err := recorder.BeginCall(ctx, metering.CallRequest{
		RunID: "run-stream", CallID: "stream-1", RequestID: "req-stream", UserID: "user-1",
		APIKeyID: 1, Model: "m", Provider: "p", Streaming: true, Body: streamBody,
	})
	if err != nil {
		t.Fatal(err)
	}
	if err := recorder.CompleteCall(ctx, stream.Call, metering.Completion{Usage: providerUsage(), Response: response}); err != nil {
		t.Fatal(err)
	}
	if _, err := recorder.BeginCall(ctx, metering.CallRequest{
		RunID: "run-stream", CallID: "stream-1", RequestID: "req-stream", UserID: "user-1",
		APIKeyID: 1, Model: "m", Provider: "p", Streaming: true, Body: streamBody,
	}); !isConflict(err) || !strings.Contains(err.Error(), "streaming") {
		t.Fatalf("completed stream must conflict without replay, got %v", err)
	}

	// Unknown is terminal and never turns into zero consumption.
	unknown, err := recorder.BeginCall(ctx, callRequest(1, "unknown-1", requestBody(4)))
	if err != nil {
		t.Fatal(err)
	}
	if err := recorder.MarkUnknown(ctx, unknown.Call); err != nil {
		t.Fatal(err)
	}
	var unknownRow database.UsageRecord
	if err := db.Where("call_id = ?", "unknown-1").First(&unknownRow).Error; err != nil {
		t.Fatal(err)
	}
	if unknownRow.Status != database.UsageStatusUnknown || unknownRow.UsageSource != database.UsageSourceUnknown ||
		unknownRow.InputTokens != 0 || unknownRow.OutputTokens != 0 || unknownRow.Replayable {
		t.Fatalf("unknown final state mismatch: %+v", unknownRow)
	}
	if _, err := recorder.BeginCall(ctx, callRequest(1, "unknown-1", requestBody(4))); !isConflict(err) || !strings.Contains(err.Error(), "without usage") {
		t.Fatalf("unknown call ID must block re-execution, got %v", err)
	}
}

func TestRecorderBoundedReplay(t *testing.T) {
	recorder, db := newRecorder(t)
	body := requestBody(1)
	begin, err := recorder.BeginCall(context.Background(), callRequest(1, "big-1", body))
	if err != nil {
		t.Fatal(err)
	}
	big := bytes.Repeat([]byte("x"), recorder.MaxReplayBody+100)
	if err := recorder.CompleteCall(context.Background(), begin.Call, metering.Completion{
		Usage: providerUsage(),
		Response: &metering.CapturedResponse{
			Status: 200, ContentType: "application/json", Headers: map[string]string{"Content-Type": "application/json"}, Body: big,
		},
	}); err != nil {
		t.Fatal(err)
	}
	var row database.UsageRecord
	if err := db.Where("call_id = ?", "big-1").First(&row).Error; err != nil {
		t.Fatal(err)
	}
	if row.Status != database.UsageStatusCompleted || row.Replayable || row.ResponseBody != "" ||
		row.InputTokens != 10 || row.OutputTokens != 5 || row.TotalTokens != 15 {
		t.Fatalf("oversized response must complete usage but not store body: %+v", row)
	}
	if _, err := recorder.BeginCall(context.Background(), callRequest(1, "big-1", body)); !isConflict(err) {
		t.Fatalf("oversized completed call must not be re-executed, got %v", err)
	}
}

func TestRecorderStorageFailuresAreNotConflicts(t *testing.T) {
	t.Run("pending insert failure", func(t *testing.T) {
		recorder, db := newRecorder(t)
		if err := db.Callback().Create().Before("gorm:create").Register("test_fail_usage_create", func(tx *gorm.DB) {
			if tx.Statement != nil && tx.Statement.Table == "usage_records" {
				tx.AddError(errors.New("connection refused"))
			}
		}); err != nil {
			t.Fatal(err)
		}
		_, err := recorder.BeginCall(context.Background(), callRequest(1, "fail-1", requestBody(1)))
		if err == nil || isConflict(err) {
			t.Fatalf("insert failure must be an ordinary (non-conflict) error: %v", err)
		}
	})
	t.Run("existing call lookup failure", func(t *testing.T) {
		recorder, db := newRecorder(t)
		ctx := context.Background()
		body := requestBody(1)
		begin, err := recorder.BeginCall(ctx, callRequest(1, "lookup-fail", body))
		if err != nil {
			t.Fatal(err)
		}
		if err := recorder.MarkUnknown(ctx, begin.Call); err != nil {
			t.Fatal(err)
		}
		if err := db.Callback().Query().Before("gorm:query").Register("test_fail_usage_query", func(tx *gorm.DB) {
			if tx.Statement != nil && tx.Statement.Table == "usage_records" {
				tx.AddError(errors.New("query timed out"))
			}
		}); err != nil {
			t.Fatal(err)
		}
		_, err = recorder.BeginCall(ctx, callRequest(1, "lookup-fail", body))
		if err == nil || isConflict(err) {
			t.Fatalf("unreadable existing state must fail closed, not become a 409: %v", err)
		}
	})
}

func TestRecorderLeaseRecoveryAndHeartbeat(t *testing.T) {
	recorder, db := newRecorder(t)
	recorder.LeaseDuration = 80 * time.Millisecond
	ctx := context.Background()

	// A still-active call renews its lease; recovery must not mark it unknown.
	active, err := recorder.BeginCall(ctx, callRequest(1, "active-1", requestBody(1)))
	if err != nil {
		t.Fatal(err)
	}
	time.Sleep(250 * time.Millisecond)
	if n, err := recorder.RecoverExpiredCalls(ctx); err != nil || n != 0 {
		t.Fatalf("active lease was recovered: n=%d err=%v", n, err)
	}
	var activeRow database.UsageRecord
	if err := db.Where("call_id = ?", "active-1").First(&activeRow).Error; err != nil {
		t.Fatal(err)
	}
	if activeRow.Status != database.UsageStatusPending || activeRow.LeaseExpiresAt == nil || !activeRow.LeaseExpiresAt.After(time.Now()) {
		t.Fatalf("active lease was not renewed: %+v", activeRow)
	}
	if err := recorder.CompleteCall(ctx, active.Call, metering.Completion{Usage: providerUsage()}); err != nil {
		t.Fatal(err)
	}

	// Simulate a crashed process: a persisted pending lease already expired.
	body := requestBody(2)
	callID := "crashed-1"
	expired := time.Now().UTC().Add(-time.Second)
	record := database.UsageRecord{
		RunID: "run-crash", CallID: &callID, RequestID: "req-crash", UserID: "user-1", APIKeyID: 1,
		Model: "m", Provider: "p", Status: database.UsageStatusPending, UsageSource: database.UsageSourceUnknown,
		RequestHash: testFingerprint(t, body), CreatedAt: time.Now().UTC(), LeaseExpiresAt: &expired,
	}
	if err := db.Create(&record).Error; err != nil {
		t.Fatal(err)
	}
	if n, err := recorder.RecoverExpiredCalls(ctx); err != nil || n != 1 {
		t.Fatalf("expired pending call was not recovered: n=%d err=%v", n, err)
	}
	var crashed database.UsageRecord
	if err := db.Where("call_id = ?", "crashed-1").First(&crashed).Error; err != nil {
		t.Fatal(err)
	}
	if crashed.Status != database.UsageStatusUnknown || crashed.UsageSource != database.UsageSourceUnknown ||
		crashed.InputTokens != 0 || crashed.LeaseExpiresAt != nil {
		t.Fatalf("expired call should be unknown with no tokens: %+v", crashed)
	}
	if _, err := recorder.BeginCall(ctx, callRequest(1, "crashed-1", body)); !isConflict(err) {
		t.Fatalf("expired pending call ID must conflict after recovery, got %v", err)
	}

	// Legacy pending rows (nil lease) are adopted once, not guessed dead by created_at.
	legacyID := "legacy-1"
	legacy := database.UsageRecord{
		RunID: "run-legacy", CallID: &legacyID, RequestID: "req-legacy", UserID: "user-1", APIKeyID: 1,
		Model: "m", Provider: "p", Status: database.UsageStatusPending, UsageSource: database.UsageSourceUnknown,
		RequestHash: testFingerprint(t, requestBody(3)), CreatedAt: time.Now().UTC().Add(-time.Hour),
	}
	if err := db.Create(&legacy).Error; err != nil {
		t.Fatal(err)
	}
	if n, err := recorder.RecoverExpiredCalls(ctx); err != nil || n != 0 {
		t.Fatalf("legacy row can only be adopted, not expired immediately: n=%d err=%v", n, err)
	}
	var adopted database.UsageRecord
	if err := db.Where("call_id = ?", "legacy-1").First(&adopted).Error; err != nil || adopted.LeaseExpiresAt == nil {
		t.Fatalf("legacy pending row was not adopted with a lease: %+v %v", adopted, err)
	}
}

func TestRecorderLeaseLossCancelsRequestContext(t *testing.T) {
	db := openMeteringDB(t)
	recorder := &metering.UsageRecorder{DB: db, WriteTimeout: time.Second, LeaseDuration: 80 * time.Millisecond, Log: zap.NewNop()}
	ctx := context.Background()
	begin, err := recorder.BeginCall(ctx, callRequest(1, "lease-loss", requestBody(4)))
	if err != nil {
		t.Fatal(err)
	}
	sqlDB, err := db.DB()
	if err != nil {
		t.Fatal(err)
	}
	// Simulate storage becoming unavailable while the model is generating. The
	// heartbeat cannot renew and must cancel the derived request context.
	_ = sqlDB.Close()
	select {
	case <-begin.Call.Context().Done():
	case <-time.After(2 * time.Second):
		t.Fatal("lost lease did not cancel the derived request context")
	}
}

func testFingerprint(t *testing.T, raw []byte) string {
	t.Helper()
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.UseNumber()
	var value any
	if err := decoder.Decode(&value); err != nil {
		t.Fatal(err)
	}
	if err := decoder.Decode(new(any)); !errors.Is(err, io.EOF) {
		t.Fatal("unexpected trailing data")
	}
	canonical, err := json.Marshal(value)
	if err != nil {
		t.Fatal(err)
	}
	digest := sha256.Sum256(canonical)
	return hex.EncodeToString(digest[:])
}

func isConflict(err error) bool {
	var conflict *metering.CallConflict
	return errors.As(err, &conflict)
}
