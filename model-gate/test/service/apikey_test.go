package service_test

import (
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"strings"
	"testing"
	"time"

	"github.com/coustea/ModelGate/internal/database"
	applogger "github.com/coustea/ModelGate/internal/logger"
	"github.com/coustea/ModelGate/internal/service"
	"go.uber.org/zap"
	"go.uber.org/zap/zaptest/observer"
)

func TestCreateValidateAPIKey(t *testing.T) {
	db := openTestDB(t)
	for _, user := range []database.User{
		{ID: "u1", Username: "alice", Status: database.UserStatusActive},
		{ID: "u2", Username: "bob", Status: database.UserStatusActive},
		{ID: "u3", Username: "carol", Status: 0},
	} {
		if err := db.Create(&user).Error; err != nil {
			t.Fatal(err)
		}
	}
	core, logs := observer.New(zap.DebugLevel)
	svc, err := service.NewAPIKeyService(db, zap.New(core))
	if err != nil {
		t.Fatal(err)
	}
	ctx := applogger.WithRequestID(t.Context(), "req-key-1")

	plain, key, err := svc.Create(ctx, "u1", "  开发环境  ", 0)
	if err != nil {
		t.Fatalf("Create failed: %v", err)
	}
	if !strings.HasPrefix(plain, "mg_") || len(plain) != 46 {
		t.Fatalf("unexpected key format: %q", plain)
	}
	if key.ID == 0 || key.Name != "开发环境" || key.KeyPrefix != plain[:11] || key.Status != database.APIKeyStatusActive {
		t.Fatalf("unexpected record: %+v", key)
	}
	digest := sha256.Sum256([]byte(plain))
	if key.KeyHash != hex.EncodeToString(digest[:]) {
		t.Fatal("stored hash does not match SHA-256 of plaintext")
	}
	if key.ExpiresAt != nil {
		t.Fatalf("permanent key must have nil expires_at: %v", key.ExpiresAt)
	}
	var stored database.APIKey
	if err := db.First(&stored, key.ID).Error; err != nil {
		t.Fatal(err)
	}
	if stored.KeyHash == plain || strings.Contains(stored.KeyHash, plain) {
		t.Fatal("database must not store plaintext key")
	}

	// 日志必须包含 user_id/request_id 且不泄露完整 Key。
	entries := logs.FilterMessage("api key created").All()
	if len(entries) != 1 {
		t.Fatalf("expected 1 creation log, got %v", entries)
	}
	if fields := entries[0].ContextMap(); fields["request_id"] != "req-key-1" || fields["user_id"] != "u1" {
		t.Fatalf("unexpected creation log fields: %v", fields)
	}
	assertNoSecretInLogs(t, entries[0].ContextMap(), plain, key.KeyHash)

	// 正数有效期。
	before := time.Now().UTC()
	plain2, key2, err := svc.Create(ctx, "u1", "second", 30*24*3600)
	if err != nil {
		t.Fatal(err)
	}
	after := time.Now().UTC()
	if plain2 == plain {
		t.Fatal("generated keys must differ")
	}
	if key2.ExpiresAt == nil || key2.ExpiresAt.Before(before.Add(30*24*time.Hour-time.Second)) || key2.ExpiresAt.After(after.Add(30*24*time.Hour+time.Second)) {
		t.Fatalf("unexpected expiration: %v", key2.ExpiresAt)
	}

	// 参数校验。
	for _, name := range []string{"", "   ", strings.Repeat("a", 101)} {
		if _, _, err := svc.Create(ctx, "u1", name, 0); !errors.Is(err, service.ErrInvalidAPIKeyName) {
			t.Fatalf("name %q: got %v, want service.ErrInvalidAPIKeyName", name, err)
		}
	}
	for _, seconds := range []int64{-1, 9223372037} {
		if _, _, err := svc.Create(ctx, "u1", "ok", seconds); !errors.Is(err, service.ErrInvalidAPIKeyExpires) {
			t.Fatalf("expires_in %d: got %v, want service.ErrInvalidAPIKeyExpires", seconds, err)
		}
	}

	// Validate 返回完整身份。
	identity, err := svc.Validate(ctx, plain)
	if err != nil {
		t.Fatalf("Validate failed: %v", err)
	}
	if identity.UserID != "u1" || identity.Username != "alice" || identity.APIKeyID != key.ID {
		t.Fatalf("unexpected identity: %+v", identity)
	}
	for _, bad := range []string{"", "mg_short", "sk-" + plain[3:], "mg_" + strings.Repeat("A", 43)} {
		if _, err := svc.Validate(ctx, bad); !errors.Is(err, service.ErrInvalidAPIKey) {
			t.Fatalf("key %q: got %v, want service.ErrInvalidAPIKey", bad, err)
		}
	}

	// 过期 Key、禁用用户 Key 均不可用。
	if err := db.Model(&database.APIKey{}).Where("id = ?", key2.ID).Update("expires_at", time.Now().UTC().Add(-time.Minute)).Error; err != nil {
		t.Fatal(err)
	}
	if _, err := svc.Validate(ctx, plain2); !errors.Is(err, service.ErrInvalidAPIKey) {
		t.Fatalf("expired key must be rejected, got %v", err)
	}
	disabledPlain, _, err := svc.Create(ctx, "u3", "disabled-user", 0)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := svc.Validate(ctx, disabledPlain); !errors.Is(err, service.ErrInvalidAPIKey) {
		t.Fatalf("disabled user key must be rejected, got %v", err)
	}

	// 列表只返回本人全部 Key（含已撤销），且不含明文。
	list, err := svc.List(ctx, "u1")
	if err != nil {
		t.Fatal(err)
	}
	if len(list) != 2 {
		t.Fatalf("expected 2 keys, got %d", len(list))
	}
	for _, item := range list {
		if item.UserID != "u1" || item.KeyHash == plain {
			t.Fatal("list leaked other user or plaintext")
		}
	}

	// 详情归属校验。
	if _, err := svc.Get(ctx, "u1", key.ID); err != nil {
		t.Fatal(err)
	}
	if _, err := svc.Get(ctx, "u2", key.ID); !errors.Is(err, service.ErrAPIKeyNotFound) {
		t.Fatalf("cross-user Get: got %v, want service.ErrAPIKeyNotFound", err)
	}

	// 撤销后立即失效，重复撤销幂等，跨用户撤销失败。
	if err := svc.Revoke(ctx, "u2", key.ID); !errors.Is(err, service.ErrAPIKeyNotFound) {
		t.Fatalf("cross-user Revoke: got %v", err)
	}
	if err := svc.Revoke(ctx, "u1", key.ID); err != nil {
		t.Fatal(err)
	}
	if err := svc.Revoke(ctx, "u1", key.ID); err != nil {
		t.Fatalf("idempotent Revoke failed: %v", err)
	}
	if _, err := svc.Validate(ctx, plain); !errors.Is(err, service.ErrInvalidAPIKey) {
		t.Fatalf("revoked key must be rejected, got %v", err)
	}
	item, err := svc.Get(ctx, "u1", key.ID)
	if err != nil || item.Status != database.APIKeyStatusRevoked {
		t.Fatalf("revoked status not persisted: %+v, %v", item, err)
	}
}

func TestNewAPIKeyServiceRejectsNilDB(t *testing.T) {
	if _, err := service.NewAPIKeyService(nil, zap.NewNop()); err == nil {
		t.Fatal("nil database must be rejected")
	}
}
