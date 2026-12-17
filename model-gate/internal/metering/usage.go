// usage.go owns the complete metering lifecycle for one model call:
// call registration, request-fingerprint idempotency, lease renewal, final usage
// persistence, bounded response replay storage, expiry recovery and Run aggregation.
// Model Runtime only passes request identity/body and receives a Call handle or Replay
// instruction; it never interprets UsageRecord, fingerprints or idempotency states.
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
	"strings"
	"sync"
	"time"

	"github.com/coustea/ModelGate/internal/database"
	"github.com/go-sql-driver/mysql"
	"go.uber.org/zap"
	"gorm.io/gorm"
)

const (
	defaultUsageWriteTimeout = 5 * time.Second
	defaultLeaseDuration     = 30 * time.Second
	defaultRecoveryInterval  = 10 * time.Second
	defaultMaxReplayBody     = 1 << 20 // 1 MiB: bounds duplicated model response bodies in MySQL.
)

// UsageRecorder owns usage persistence and idempotency state transitions.
// Write operations use a bounded context detached from client cancellation so a
// completed model call can still be recorded after the caller disconnects.
type UsageRecorder struct {
	DB            *gorm.DB
	WriteTimeout  time.Duration
	LeaseDuration time.Duration
	MaxReplayBody int
	Log           *zap.Logger
}

// UsageResult is the normalized, validated result written when a call completes.
// Response caching metadata is passed separately as CapturedResponse so this
// value remains purely a token accounting fact.
type UsageResult struct {
	InputTokens     int64
	OutputTokens    int64
	TotalTokens     int64
	CachedTokens    int64
	ReasoningTokens int64
	UsageSource     string
}

// CapturedResponse is a complete successful non-stream response offered by Model
// Runtime for possible replay. UsageRecorder decides whether it is stored, based
// on call identity, streaming mode, status and MaxReplayBody.
type CapturedResponse struct {
	Status      int
	ContentType string
	Headers     map[string]string
	Body        []byte
}

// Completion carries the terminal accounting result for a started call.
type Completion struct {
	Usage    UsageResult
	Response *CapturedResponse
}

// CallRequest contains the authoritative facts Model Runtime knows before the
// upstream request: credentials identity, correlation IDs, model, provider and
// the raw request body (fingerprinted only when X-Call-ID is present).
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

// Call is an opaque handle for one persisted pending usage record. Its Context
// is canceled if the lease is lost, stopping an upstream generation that can no
// longer be safely recorded. Callers must finish every Call via CompleteCall or
// MarkUnknown.
type Call struct {
	id        int64
	callID    string
	streaming bool

	mu             sync.Mutex
	leaseExpiresAt time.Time

	leaseDone     chan struct{}
	stopHeartbeat context.CancelFunc
	cancelRequest context.CancelFunc
	ctx           context.Context
}

// Context returns the context to use for the upstream model request. It is
// canceled when the caller's context ends or the lease can no longer be renewed.
func (c *Call) Context() context.Context {
	return c.ctx
}

// leaseDeadline returns the last lease expiry successfully persisted.
func (c *Call) leaseDeadline() time.Time {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.leaseExpiresAt
}

// setLeaseDeadline records a successful lease renewal.
func (c *Call) setLeaseDeadline(deadline time.Time) {
	c.mu.Lock()
	c.leaseExpiresAt = deadline
	c.mu.Unlock()
}

// stopLease stops the heartbeat and releases the derived request context. It is
// idempotent and waits for the heartbeat so no renewal races the final update.
func (c *Call) stopLease() {
	c.stopHeartbeat()
	<-c.leaseDone
	c.cancelRequest()
}

// Replay is an already-completed, replayable non-stream response. Model Runtime
// only writes these status/headers/body bytes; all replay eligibility decisions
// were made by UsageRecorder from the persisted state.
type Replay struct {
	Status  int
	Headers map[string]string
	Body    []byte
}

// BeginResult is either a newly owned pending Call or a Replay instruction.
type BeginResult struct {
	Call   *Call
	Replay *Replay
}

// CallConflict is a user-safe, terminal idempotency conflict. Every lookup and
// state decision stays inside Metering; HTTP layers only map this error to 409.
type CallConflict struct {
	Message string
}

// Error returns the stable client-facing conflict reason.
func (e *CallConflict) Error() string { return e.Message }

// RunUsage is the aggregated usage of one Run. model_calls counts terminal calls
// (completed + unknown), while token sums include only completed rows; unknown
// usage is never presented as zero consumption.
type RunUsage struct {
	ModelCalls      int64  `json:"model_calls"`
	PendingCalls    int64  `json:"pending_calls"`
	UnknownCalls    int64  `json:"unknown_calls"`
	InputTokens     *int64 `json:"input_tokens"`
	OutputTokens    *int64 `json:"output_tokens"`
	TotalTokens     *int64 `json:"total_tokens"`
	CachedTokens    int64  `json:"cached_tokens"`
	ReasoningTokens int64  `json:"reasoning_tokens"`
	Complete        bool   `json:"complete"`
	UsageSource     string `json:"usage_source"`
}

// runUsageRow holds raw aggregate columns before deriving the public RunUsage.
type runUsageRow struct {
	RunID           string `gorm:"column:run_id"`
	CompletedCalls  int64  `gorm:"column:completed_calls"`
	PendingCalls    int64  `gorm:"column:pending_calls"`
	UnknownCalls    int64  `gorm:"column:unknown_calls"`
	InputTokens     *int64 `gorm:"column:input_tokens"`
	OutputTokens    *int64 `gorm:"column:output_tokens"`
	TotalTokens     *int64 `gorm:"column:total_tokens"`
	CachedTokens    int64  `gorm:"column:cached_tokens"`
	ReasoningTokens int64  `gorm:"column:reasoning_tokens"`
	ProviderCalls   int64  `gorm:"column:provider_calls"`
	EstimatedCalls  int64  `gorm:"column:estimated_calls"`
}

// runUsageSelect keeps status counting separate from token aggregation: an
// unknown call is visible as a terminal call but contributes no fabricated tokens.
const runUsageSelect = `COALESCE(SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END), 0) AS completed_calls,
	COALESCE(SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END), 0) AS pending_calls,
	COALESCE(SUM(CASE WHEN status = 'unknown' THEN 1 ELSE 0 END), 0) AS unknown_calls,
	SUM(CASE WHEN status = 'completed' THEN input_tokens END) AS input_tokens,
	SUM(CASE WHEN status = 'completed' THEN output_tokens END) AS output_tokens,
	SUM(CASE WHEN status = 'completed' THEN total_tokens END) AS total_tokens,
	COALESCE(SUM(CASE WHEN status = 'completed' THEN cached_tokens ELSE 0 END), 0) AS cached_tokens,
	COALESCE(SUM(CASE WHEN status = 'completed' THEN reasoning_tokens ELSE 0 END), 0) AS reasoning_tokens,
	COALESCE(SUM(CASE WHEN status = 'completed' AND usage_source = 'provider' THEN 1 ELSE 0 END), 0) AS provider_calls,
	COALESCE(SUM(CASE WHEN status = 'completed' AND usage_source = 'estimated' THEN 1 ELSE 0 END), 0) AS estimated_calls`

// toRunUsage converts aggregate columns into the API contract.
func (row runUsageRow) toRunUsage() RunUsage {
	recorded := row.CompletedCalls + row.PendingCalls + row.UnknownCalls
	return RunUsage{
		ModelCalls:      row.CompletedCalls + row.UnknownCalls,
		PendingCalls:    row.PendingCalls,
		UnknownCalls:    row.UnknownCalls,
		InputTokens:     row.InputTokens,
		OutputTokens:    row.OutputTokens,
		TotalTokens:     row.TotalTokens,
		CachedTokens:    row.CachedTokens,
		ReasoningTokens: row.ReasoningTokens,
		Complete:        recorded > 0 && row.PendingCalls == 0 && row.UnknownCalls == 0,
		UsageSource:     runUsageSource(row.ProviderCalls, row.EstimatedCalls),
	}
}

// runUsageSource computes the mixed provider/estimated source for completed rows.
func runUsageSource(providerCalls, estimatedCalls int64) string {
	switch {
	case providerCalls > 0 && estimatedCalls > 0:
		return "mixed"
	case providerCalls > 0:
		return database.UsageSourceProvider
	case estimatedCalls > 0:
		return database.UsageSourceEstimated
	default:
		return database.UsageSourceUnknown
	}
}

// logger returns the recorder's logger without making callers nil-check it.
func (r *UsageRecorder) logger() *zap.Logger {
	if r.Log == nil {
		return zap.NewNop()
	}
	return r.Log
}

// writeContext detaches a write from client cancellation but keeps a bounded timeout.
func (r *UsageRecorder) writeContext(ctx context.Context) (context.Context, context.CancelFunc) {
	timeout := r.WriteTimeout
	if timeout <= 0 {
		timeout = defaultUsageWriteTimeout
	}
	return context.WithTimeout(context.WithoutCancel(ctx), timeout)
}

// leaseDuration returns the effective pending-call lease.
func (r *UsageRecorder) leaseDuration() time.Duration {
	if r.LeaseDuration > 0 {
		return r.LeaseDuration
	}
	return defaultLeaseDuration
}

// maxReplayBody returns the configured response-body replay limit.
func (r *UsageRecorder) maxReplayBody() int {
	if r.MaxReplayBody > 0 {
		return r.MaxReplayBody
	}
	return defaultMaxReplayBody
}

// recoveryInterval keeps a comfortable fraction of the lease so a healthy
// process renews well before another instance considers the lease expired.
func (r *UsageRecorder) recoveryInterval() time.Duration {
	interval := r.leaseDuration() / 3
	if interval < time.Millisecond {
		return time.Millisecond
	}
	if interval > defaultRecoveryInterval {
		return defaultRecoveryInterval
	}
	return interval
}

// ForRun aggregates one Run scoped by API Key; a missing Run returns zero values.
func (r *UsageRecorder) ForRun(ctx context.Context, keyID int64, runID string) (RunUsage, error) {
	var row runUsageRow
	err := r.DB.WithContext(ctx).Model(&database.UsageRecord{}).
		Select(runUsageSelect).
		Where("api_key_id = ? AND run_id = ?", keyID, runID).
		Scan(&row).Error
	if err != nil {
		return RunUsage{}, err
	}
	return row.toRunUsage(), nil
}

// ForRuns aggregates several Runs for one API Key in a single grouped SQL query.
func (r *UsageRecorder) ForRuns(ctx context.Context, keyID int64, runIDs []string) (map[string]RunUsage, error) {
	result := make(map[string]RunUsage, len(runIDs))
	if len(runIDs) == 0 {
		return result, nil
	}
	var rows []runUsageRow
	err := r.DB.WithContext(ctx).Model(&database.UsageRecord{}).
		Select("run_id, "+runUsageSelect).
		Where("api_key_id = ? AND run_id IN ?", keyID, runIDs).
		Group("run_id").
		Scan(&rows).Error
	if err != nil {
		return nil, err
	}
	for _, row := range rows {
		result[row.RunID] = row.toRunUsage()
	}
	return result, nil
}

// BeginCall registers a pending call before the upstream request is made.
//
// With X-Call-ID this method also resolves all idempotency states. It returns a
// Replay for a completed replayable response, a CallConflict for a confirmed
// conflict (including a just-expired pending lease), and an ordinary storage
// error when the state cannot be confirmed. The caller must stop on any error:
// uncertain database state must never lead to a duplicate upstream call.
func (r *UsageRecorder) BeginCall(ctx context.Context, in CallRequest) (BeginResult, error) {
	if r == nil || r.DB == nil {
		return BeginResult{}, errors.New("usage recorder has no database")
	}
	var requestHash string
	if in.CallID != "" {
		canonical, err := canonicalRequest(in.Body)
		if err != nil {
			return BeginResult{}, fmt.Errorf("%w: invalid request body", ErrInvalidRequest)
		}
		digest := sha256.Sum256(canonical)
		requestHash = hex.EncodeToString(digest[:])
	}

	now := time.Now().UTC()
	ttl := r.leaseDuration()
	record := database.UsageRecord{
		RunID:          in.RunID,
		RequestID:      in.RequestID,
		UserID:         in.UserID,
		APIKeyID:       in.APIKeyID,
		Model:          in.Model,
		Provider:       in.Provider,
		Status:         database.UsageStatusPending,
		UsageSource:    database.UsageSourceUnknown,
		Streaming:      in.Streaming,
		RequestHash:    requestHash,
		CreatedAt:      now,
		UpdatedAt:      &now,
		LeaseExpiresAt: ptrTime(now.Add(ttl)),
	}
	if in.CallID != "" {
		record.CallID = &in.CallID
	}

	wctx, cancel := r.writeContext(ctx)
	err := r.DB.WithContext(wctx).Create(&record).Error
	cancel()
	if err == nil {
		return BeginResult{Call: r.activateCall(ctx, &record, ttl)}, nil
	}
	if in.CallID == "" || !isUniqueConstraintError(err) {
		// Connection, transaction and other storage failures cannot prove state;
		// returning an error makes the HTTP layer fail closed with 503.
		return BeginResult{}, fmt.Errorf("register pending call: %w", err)
	}

	// A duplicate insert is only evidence that another row may own the unique
	// key. Re-read it with a bounded context and decide entirely from its state.
	return r.resolveExistingCall(ctx, in.APIKeyID, in.CallID, requestHash, now)
}

// resolveExistingCall handles the unique-conflict path of BeginCall. It reloads
// the persisted row and applies the specified fingerprint/status semantics. A
// missing or unreadable row is a storage failure, never a license to forward.
func (r *UsageRecorder) resolveExistingCall(ctx context.Context, keyID int64, callID, requestHash string, now time.Time) (BeginResult, error) {
	for attempt := 0; attempt < 3; attempt++ {
		existing, err := r.findByCallID(ctx, keyID, callID)
		if err != nil {
			return BeginResult{}, fmt.Errorf("read existing call: %w", err)
		}
		if existing == nil {
			return BeginResult{}, errors.New("call ID conflict without a readable existing record")
		}
		if existing.RequestHash != requestHash {
			return BeginResult{}, &CallConflict{Message: "call ID already used with a different request"}
		}

		switch existing.Status {
		case database.UsageStatusPending:
			// A nil lease only exists for rows written by an older version. Such a
			// row has not yet been adopted by recovery; never guess that it is dead.
			if existing.LeaseExpiresAt == nil || now.Before(*existing.LeaseExpiresAt) {
				return BeginResult{}, &CallConflict{Message: "call ID is still in progress"}
			}
			// The lease is confirmed expired: atomically convert it to the unknown
			// terminal state. The conditional update prevents racing a renewal.
			wctx, cancel := r.writeContext(ctx)
			result := r.DB.WithContext(wctx).Model(&database.UsageRecord{}).
				Where("id = ? AND status = ? AND lease_expires_at IS NOT NULL AND lease_expires_at <= ?",
					existing.ID, database.UsageStatusPending, now).
				Updates(map[string]any{
					"status":                database.UsageStatusUnknown,
					"usage_source":          database.UsageSourceUnknown,
					"input_tokens":          0,
					"output_tokens":         0,
					"total_tokens":          0,
					"cached_tokens":         0,
					"reasoning_tokens":      0,
					"response_status":       0,
					"response_content_type": "",
					"response_headers":      "",
					"response_body":         "",
					"replayable":            false,
					"lease_expires_at":      nil,
					"updated_at":            now,
				}).Error
			cancel()
			if result != nil {
				return BeginResult{}, fmt.Errorf("expire stale pending call: %w", result)
			}
			// Reload after the conditional update: another instance may have
			// completed the call or renewed its lease between our read and update.
			continue

		case database.UsageStatusCompleted:
			if existing.Streaming {
				return BeginResult{}, &CallConflict{Message: "call ID already completed as streaming request and cannot be replayed"}
			}
			if replay := buildReplay(existing); replay != nil {
				return BeginResult{Replay: replay}, nil
			}
			return BeginResult{}, &CallConflict{Message: "call ID already completed without replayable response"}

		case database.UsageStatusUnknown:
			return BeginResult{}, &CallConflict{Message: "call ID already ended without usage"}

		default:
			return BeginResult{}, &CallConflict{Message: "call ID conflict"}
		}
	}
	return BeginResult{}, errors.New("call ID state kept changing; cannot confirm idempotency")
}

// findByCallID reads one record scoped by the authenticated API key. The unique
// constraint is (api_key_id, call_id); call_id alone is never a safe lookup key.
func (r *UsageRecorder) findByCallID(ctx context.Context, keyID int64, callID string) (*database.UsageRecord, error) {
	wctx, cancel := r.writeContext(ctx)
	defer cancel()
	var record database.UsageRecord
	err := r.DB.WithContext(wctx).
		Where("api_key_id = ? AND call_id = ?", keyID, callID).
		First(&record).Error
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	return &record, nil
}

// buildReplay returns a replayable response only when persistence explicitly
// marked it replayable (valid call ID, completed, non-streaming, body within cap).
func buildReplay(record *database.UsageRecord) *Replay {
	if record == nil || !record.Replayable || record.Streaming || record.ResponseStatus == 0 ||
		len(record.ResponseBody) == 0 {
		return nil
	}
	headers := make(map[string]string)
	if record.ResponseHeaders != "" {
		if err := json.Unmarshal([]byte(record.ResponseHeaders), &headers); err != nil {
			return nil
		}
		if headers == nil {
			headers = make(map[string]string)
		}
	}
	if record.ResponseContentType != "" {
		headers["Content-Type"] = record.ResponseContentType
	}
	return &Replay{Status: record.ResponseStatus, Headers: headers, Body: []byte(record.ResponseBody)}
}

// activateCall creates the request context and lease heartbeat for a pending row.
func (r *UsageRecorder) activateCall(parent context.Context, record *database.UsageRecord, ttl time.Duration) *Call {
	callCtx, cancelRequest := context.WithCancel(parent)
	leaseCtx, cancelLease := context.WithCancel(parent)
	call := &Call{
		id:             record.ID,
		callID:         valueOrEmpty(record.CallID),
		streaming:      record.Streaming,
		leaseExpiresAt: *record.LeaseExpiresAt,
		leaseDone:      make(chan struct{}),
		stopHeartbeat:  cancelLease,
		cancelRequest:  cancelRequest,
		ctx:            callCtx,
	}
	go r.keepLease(leaseCtx, call, ttl)
	return call
}

// keepLease renews the pending row's lease at one third of its duration. If a
// renewal repeatedly fails until the last confirmed deadline passes, it cancels
// the derived request context so an unrecordable generation cannot keep running.
func (r *UsageRecorder) keepLease(ctx context.Context, call *Call, ttl time.Duration) {
	defer close(call.leaseDone)
	interval := ttl / 3
	if interval < time.Millisecond {
		interval = time.Millisecond
	}
	ticker := time.NewTicker(interval)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case now := <-ticker.C:
			if !now.Before(call.leaseDeadline()) {
				// We can no longer prove the lease is valid. Stop generation
				// rather than risk recovery marking a still-running call unknown.
				call.cancelRequest()
				return
			}
			next := time.Now().UTC().Add(ttl)
			wctx, cancel := r.writeContext(ctx)
			result := r.DB.WithContext(wctx).Model(&database.UsageRecord{}).
				Where("id = ? AND status = ?", call.id, database.UsageStatusPending).
				Updates(map[string]any{"lease_expires_at": next, "updated_at": time.Now().UTC()})
			cancel()
			if result.Error != nil {
				r.logger().Error("renew usage lease failed",
					zap.Int64("usage_id", call.id), zap.Error(result.Error))
				continue
			}
			if result.RowsAffected == 0 {
				// The row is no longer pending: recovery or another process owns
				// its terminal state. Cancel this generation immediately.
				call.cancelRequest()
				return
			}
			call.setLeaseDeadline(next)
		}
	}
}

// CompleteCall atomically transitions a pending row to completed, persists Usage
// and optionally stores a bounded, replayable non-stream response. It never
// overwrites a row already finalized by recovery or another process.
func (r *UsageRecorder) CompleteCall(ctx context.Context, call *Call, completion Completion) error {
	if r == nil || r.DB == nil {
		return errors.New("usage recorder has no database")
	}
	if call == nil {
		return errors.New("cannot complete a nil call")
	}
	if err := validateUsageResult(completion.Usage); err != nil {
		call.stopLease()
		return err
	}

	now := time.Now().UTC()
	updates := map[string]any{
		"status":                database.UsageStatusCompleted,
		"usage_source":          completion.Usage.UsageSource,
		"input_tokens":          completion.Usage.InputTokens,
		"output_tokens":         completion.Usage.OutputTokens,
		"total_tokens":          completion.Usage.TotalTokens,
		"cached_tokens":         completion.Usage.CachedTokens,
		"reasoning_tokens":      completion.Usage.ReasoningTokens,
		"response_status":       0,
		"response_content_type": "",
		"response_headers":      "",
		"response_body":         "",
		"replayable":            false,
		"lease_expires_at":      nil,
		"updated_at":            now,
	}

	// Only a request that carried a Call-ID can ever be replayed. Big bodies are
	// still accounted as completed, but are explicitly stored as non-replayable.
	if call.callID != "" && !call.streaming && completion.Response != nil {
		resp := completion.Response
		updates["response_status"] = resp.Status
		updates["response_content_type"] = resp.ContentType
		headers := resp.Headers
		encoded, err := json.Marshal(headers)
		if err != nil {
			return fmt.Errorf("encode replay headers: %w", err)
		}
		updates["response_headers"] = string(encoded)
		if resp.Status >= 200 && resp.Status < 300 && len(resp.Body) > 0 && len(resp.Body) <= r.maxReplayBody() {
			updates["replayable"] = true
			updates["response_body"] = string(resp.Body)
		}
	}

	wctx, cancel := r.writeContext(ctx)
	defer cancel()
	result := r.DB.WithContext(wctx).Model(&database.UsageRecord{}).
		Where("id = ? AND status = ?", call.id, database.UsageStatusPending).
		Updates(updates)
	// Keep the lease alive while the completion UPDATE is in flight, then stop
	// the heartbeat on every outcome so a failed write can be recovered.
	call.stopLease()
	if result.Error != nil {
		return fmt.Errorf("persist completed usage: %w", result.Error)
	}
	if result.RowsAffected == 0 {
		return errors.New("call is no longer pending; final usage was not overwritten")
	}
	return nil
}

// MarkUnknown atomically records the unknown terminal state. Unknown is a real
// state, not zero consumption: token columns are cleared and usage_source is
// unknown, so Run aggregates surface incomplete accounting instead of zero cost.
func (r *UsageRecorder) MarkUnknown(ctx context.Context, call *Call) error {
	if r == nil || r.DB == nil {
		return errors.New("usage recorder has no database")
	}
	if call == nil {
		return errors.New("cannot mark a nil call unknown")
	}
	now := time.Now().UTC()
	wctx, cancel := r.writeContext(ctx)
	defer cancel()
	result := r.DB.WithContext(wctx).Model(&database.UsageRecord{}).
		Where("id = ? AND status = ?", call.id, database.UsageStatusPending).
		Updates(map[string]any{
			"status":                database.UsageStatusUnknown,
			"usage_source":          database.UsageSourceUnknown,
			"input_tokens":          0,
			"output_tokens":         0,
			"total_tokens":          0,
			"cached_tokens":         0,
			"reasoning_tokens":      0,
			"response_status":       0,
			"response_content_type": "",
			"response_headers":      "",
			"response_body":         "",
			"replayable":            false,
			"lease_expires_at":      nil,
			"updated_at":            now,
		})
	// Keep renewing until the terminal UPDATE finishes; on failure the lease is
	// still stopped so background recovery can eventually mark the row unknown.
	call.stopLease()
	if result.Error != nil {
		return fmt.Errorf("persist unknown usage: %w", result.Error)
	}
	if result.RowsAffected > 0 {
		return nil
	}
	// Recovery may already have marked this same row unknown. That terminal state
	// is equivalent, so treat it as success; never overwrite completed.
	var current database.UsageRecord
	if err := r.DB.WithContext(wctx).Select("status").First(&current, call.id).Error; err != nil {
		return fmt.Errorf("read call state after unknown update: %w", err)
	}
	if current.Status == database.UsageStatusUnknown {
		return nil
	}
	return fmt.Errorf("call is %s, cannot mark unknown", current.Status)
}

// RecoverExpiredCalls adopts legacy pending rows (created before leases existed)
// once, then converts only rows whose persisted lease has expired to unknown.
// A long-running SSE call renews its lease; recovery never uses created_at as a
// proxy for liveness. Conditional updates make this safe across multiple instances.
func (r *UsageRecorder) RecoverExpiredCalls(ctx context.Context) (int64, error) {
	if r == nil || r.DB == nil {
		return 0, errors.New("usage recorder has no database")
	}
	now := time.Now().UTC()
	wctx, cancel := r.writeContext(ctx)
	defer cancel()
	lease := now.Add(r.leaseDuration())
	if err := r.DB.WithContext(wctx).Model(&database.UsageRecord{}).
		Where("status = ? AND lease_expires_at IS NULL", database.UsageStatusPending).
		Updates(map[string]any{"lease_expires_at": lease, "updated_at": now}).Error; err != nil {
		return 0, fmt.Errorf("adopt legacy pending calls: %w", err)
	}
	result := r.DB.WithContext(wctx).Model(&database.UsageRecord{}).
		Where("status = ? AND lease_expires_at IS NOT NULL AND lease_expires_at <= ?",
			database.UsageStatusPending, now).
		Updates(map[string]any{
			"status":                database.UsageStatusUnknown,
			"usage_source":          database.UsageSourceUnknown,
			"input_tokens":          0,
			"output_tokens":         0,
			"total_tokens":          0,
			"cached_tokens":         0,
			"reasoning_tokens":      0,
			"response_status":       0,
			"response_content_type": "",
			"response_headers":      "",
			"response_body":         "",
			"replayable":            false,
			"lease_expires_at":      nil,
			"updated_at":            now,
		})
	if result.Error != nil {
		return 0, fmt.Errorf("recover expired pending calls: %w", result.Error)
	}
	return result.RowsAffected, nil
}

// RunRecovery periodically recovers expired pending calls until ctx is done.
// It is intentionally a tiny loop in Metering, not a separate job framework.
func (r *UsageRecorder) RunRecovery(ctx context.Context) {
	interval := r.recoveryInterval()
	ticker := time.NewTicker(interval)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			if n, err := r.RecoverExpiredCalls(ctx); err != nil {
				r.logger().Error("recover expired usage calls failed", zap.Error(err))
			} else if n > 0 {
				r.logger().Warn("recovered expired pending usage calls", zap.Int64("count", n))
			}
		}
	}
}

// validateUsageResult enforces the accounting invariants at the persistence
// boundary so malformed provider/estimation input cannot contaminate Run totals.
func validateUsageResult(result UsageResult) error {
	if result.InputTokens < 0 || result.OutputTokens < 0 || result.CachedTokens < 0 || result.ReasoningTokens < 0 {
		return errors.New("usage tokens must be non-negative")
	}
	if result.CachedTokens > result.InputTokens {
		return errors.New("cached_tokens must not exceed prompt_tokens")
	}
	if result.ReasoningTokens > result.OutputTokens {
		return errors.New("reasoning_tokens must not exceed completion_tokens")
	}
	if result.TotalTokens != result.InputTokens+result.OutputTokens {
		return errors.New("total_tokens must equal prompt_tokens + completion_tokens")
	}
	if result.UsageSource != database.UsageSourceProvider && result.UsageSource != database.UsageSourceEstimated {
		return errors.New("completed usage requires provider or estimated source")
	}
	return nil
}

// canonicalRequest returns key-sorted JSON that preserves numeric literals and
// rejects trailing data. It is the sole definition of the X-Call-ID fingerprint.
func canonicalRequest(raw []byte) ([]byte, error) {
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.UseNumber()
	var value any
	if err := decoder.Decode(&value); err != nil {
		return nil, err
	}
	var trailing any
	if err := decoder.Decode(&trailing); err != io.EOF {
		return nil, errors.New("unexpected trailing data")
	}
	return json.Marshal(value)
}

// isUniqueConstraintError distinguishes a uniqueness collision from connection
// or transaction failures. Both the translated GORM sentinel and driver errors
// are recognized so this stays correct with and without TranslateError.
func isUniqueConstraintError(err error) bool {
	if err == nil {
		return false
	}
	if errors.Is(err, gorm.ErrDuplicatedKey) {
		return true
	}
	var mysqlErr *mysql.MySQLError
	if errors.As(err, &mysqlErr) && mysqlErr.Number == 1062 {
		return true
	}
	message := strings.ToLower(err.Error())
	return strings.Contains(message, "duplicate entry") ||
		strings.Contains(message, "unique constraint failed") ||
		strings.Contains(message, "unique constraint")
}

// ptrTime returns a pointer to a copy of t for nullable persistence fields.
func ptrTime(t time.Time) *time.Time { return &t }

// valueOrEmpty dereferences an optional call ID without changing nil semantics.
func valueOrEmpty(value *string) string {
	if value == nil {
		return ""
	}
	return *value
}
