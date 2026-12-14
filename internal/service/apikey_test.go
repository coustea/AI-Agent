// apikey_test.go 验证 API Key 的生成、共享存储、解析校验以及日志脱敏和 request_id 关联。

package service

import (
	"context"
	"errors"
	"strings"
	"testing"
	"time"

	"github.com/coustea/ModelGate/internal/logger"
	"github.com/coustea/ModelGate/internal/redistest"
	"go.uber.org/zap"
	"go.uber.org/zap/zaptest/observer"
)

const testSecret = "test-secret-material"

// TestNewAPIKeyServiceRejectsMissingDependencies 验证缺少 Redis 或签发材料时初始化失败。
func TestNewAPIKeyServiceRejectsMissingDependencies(t *testing.T) {
	if _, err := NewAPIKeyService(nil, testSecret, zap.NewNop()); err == nil {
		t.Fatal("expected error when redis client is nil")
	}
	store := &redistest.Store{}
	if _, err := NewAPIKeyService(store.Client(t), "", zap.NewNop()); !errors.Is(err, ErrAPIKeySecretRequired) {
		t.Fatalf("expected ErrAPIKeySecretRequired, got %v", err)
	}
}

func TestAPIKeyServiceGenerateAndValidate(t *testing.T) {
	store := &redistest.Store{}
	core, logs := observer.New(zap.DebugLevel)
	svc, err := NewAPIKeyService(store.Client(t), testSecret, zap.New(core))
	if err != nil {
		t.Fatal(err)
	}

	ctx := logger.WithRequestID(t.Context(), "req-apikey-1")

	apiKey, err := svc.Generate(ctx, time.Hour)
	if err != nil {
		t.Fatalf("Generate failed: %v", err)
	}
	if !strings.HasPrefix(apiKey, "sk-") {
		t.Fatalf("expected sk- prefix, got %q", apiKey)
	}
	if store.TTL != time.Hour {
		t.Fatalf("got TTL %v, want 1h", store.TTL)
	}
	if len(store.Data) != 1 {
		t.Fatalf("expected 1 key stored in redis, got %d", len(store.Data))
	}
	storedKey, ok := store.Data[apiKeyRedisKey]
	if !ok || storedKey != apiKey {
		t.Fatalf("redis must store retrievable api key under %q, got %q", apiKeyRedisKey, storedKey)
	}
	// 验证生成日志包含 service 与 request_id，且不泄露明文密钥。
	entries := logs.FilterMessage("api key generated").All()
	if len(entries) != 1 {
		t.Fatalf("expected 1 generate log, got %v", entries)
	}
	fields := entries[0].ContextMap()
	if fields["service"] != "api_key" || fields["request_id"] != "req-apikey-1" {
		t.Fatalf("unexpected log fields: %v", fields)
	}
	for _, v := range fields {
		if s, ok := v.(string); ok && (strings.Contains(s, apiKey) || strings.Contains(s, testSecret)) {
			t.Fatalf("sensitive value leaked in log field: %q", s)
		}
	}

	// 验证 Validate 正常解析与未命中分支。
	valid, err := svc.Validate(ctx, apiKey)
	if err != nil || !valid {
		t.Fatalf("Validate got (%v, %v); want (true, nil)", valid, err)
	}
	if ok, err := svc.Validate(ctx, "sk-not-exists"); err != nil || ok {
		t.Fatalf("missing key should return (false, nil), got (%v, %v)", ok, err)
	}
	if ok, err := svc.Validate(ctx, "invalid-format"); err != nil || ok {
		t.Fatalf("invalid key format should return (false, nil), got (%v, %v)", ok, err)
	}

	// 参数非法时不应误删当前有效 API Key。
	if _, err := svc.Generate(ctx, -time.Second); !errors.Is(err, ErrInvalidExpiration) {
		t.Fatalf("expected ErrInvalidExpiration, got %v", err)
	}
	if ok, err := svc.Validate(ctx, apiKey); err != nil || !ok {
		t.Fatalf("invalid generate request must not delete existing api key: (%v, %v)", ok, err)
	}

	// 覆盖写入失败时，已有的 API Key 仍可用。
	store.SetErr = errors.New("redis rejected write")
	if _, err := svc.Generate(ctx, 0); !errors.Is(err, store.SetErr) {
		t.Fatalf("expected redis set error, got %v", err)
	}
	store.SetErr = nil
	if ok, err := svc.Validate(ctx, apiKey); err != nil || !ok {
		t.Fatalf("failed write must preserve the old api key: (%v, %v)", ok, err)
	}

	// 成功轮换后，旧 Key 失效，新 Key 使用本次请求的有效期。
	newAPIKey, err := svc.Generate(ctx, 0)
	if err != nil {
		t.Fatalf("second Generate failed: %v", err)
	}
	if newAPIKey == apiKey {
		t.Fatal("expected regenerated api key to differ from old one")
	}
	if store.TTL != 0 {
		t.Fatalf("expected no expiration after rotation, got TTL %v", store.TTL)
	}
	if len(store.Data) != 1 {
		t.Fatalf("system must only keep 1 api key, got %d", len(store.Data))
	}
	if ok, err := svc.Validate(ctx, apiKey); err != nil || ok {
		t.Fatalf("old api key must be invalid after rotation, got (%v, %v)", ok, err)
	}
	if ok, err := svc.Validate(ctx, newAPIKey); err != nil || !ok {
		t.Fatalf("new api key must be valid after rotation, got (%v, %v)", ok, err)
	}
}

func TestAPIKeyServiceErrors(t *testing.T) {
	store := &redistest.Store{SetErr: errors.New("redis down"), GetErr: errors.New("redis down")}
	svc, err := NewAPIKeyService(store.Client(t), testSecret, zap.NewNop())
	if err != nil {
		t.Fatal(err)
	}

	if _, err := svc.Generate(t.Context(), 0); err == nil {
		t.Fatal("expected redis set error")
	}
	if _, err := svc.Validate(t.Context(), "sk-demo"); err == nil {
		t.Fatal("expected redis get error")
	}
}

// TestCurrentAPIKey 验证领取只读取数据，并区分缺失、过期、旧哈希和 Redis 故障。
func TestCurrentAPIKey(t *testing.T) {
	for _, tc := range []struct {
		name, stored    string
		getErr, wantErr error
	}{
		{name: "existing", stored: "sk-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"},
		{name: "missing or expired", wantErr: ErrAPIKeyUnavailable},
		{name: "legacy hash requires rotation", stored: "j1F5VpLwzsARi2jHx_iJVAtyDQSa_5-EPum5kuz8Shg", wantErr: ErrAPIKeyUnavailable},
		{name: "legacy hash with key prefix", stored: "sk-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA", wantErr: ErrAPIKeyUnavailable},
		{name: "empty token", stored: "sk-", wantErr: ErrAPIKeyUnavailable},
		{name: "redis failure", getErr: context.Canceled, wantErr: context.Canceled},
	} {
		t.Run(tc.name, func(t *testing.T) {
			store := &redistest.Store{Data: map[string]string{}, GetErr: tc.getErr, TTL: time.Hour}
			if tc.stored != "" {
				store.Data[apiKeyRedisKey] = tc.stored
			}
			svc, err := NewAPIKeyService(store.Client(t), testSecret, zap.NewNop())
			if err != nil {
				t.Fatal(err)
			}
			key, err := svc.Current(t.Context())
			if !errors.Is(err, tc.wantErr) {
				t.Fatalf("Current error: %v, want %v", err, tc.wantErr)
			}
			if tc.wantErr == nil && key != tc.stored {
				t.Fatal("returned key differs from stored key")
			}
			if tc.wantErr != nil && key != "" {
				t.Fatal("failed fetch returned a key")
			}
			if store.TTL != time.Hour || store.Data[apiKeyRedisKey] != tc.stored {
				t.Fatal("fetch modified storage or expiration")
			}
		})
	}
}
