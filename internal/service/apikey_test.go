// apikey_test.go 验证 API Key 的生成、共享存储、解析校验以及日志脱敏和 request_id 关联。

package service

import (
	"context"
	"errors"
	"strings"
	"testing"
	"time"

	"github.com/coustea/ModelGate/internal/logger"
	"github.com/redis/go-redis/v9"
	"go.uber.org/zap"
	"go.uber.org/zap/zaptest/observer"
)

type fakeRedisHook struct {
	data    map[string]string
	lastTTL time.Duration
	setErr  error
	getErr  error
	delErr  error
}

func (h *fakeRedisHook) DialHook(next redis.DialHook) redis.DialHook { return next }

func (h *fakeRedisHook) ProcessPipelineHook(next redis.ProcessPipelineHook) redis.ProcessPipelineHook {
	return next
}

func (h *fakeRedisHook) ProcessHook(next redis.ProcessHook) redis.ProcessHook {
	return func(ctx context.Context, cmd redis.Cmder) error {
		switch c := cmd.(type) {
		case *redis.StatusCmd:
			if strings.EqualFold(c.Name(), "set") {
				if h.setErr != nil {
					c.SetErr(h.setErr)
					return h.setErr
				}
				args := c.Args()
				if h.data == nil {
					h.data = make(map[string]string)
				}
				h.data[args[1].(string)] = args[2].(string)
				h.lastTTL = 0
				if len(args) >= 5 {
					unit := strings.ToLower(args[3].(string))
					switch unit {
					case "ex":
						h.lastTTL = time.Duration(args[4].(int64)) * time.Second
					case "px":
						h.lastTTL = time.Duration(args[4].(int64)) * time.Millisecond
					}
				}
				c.SetVal("OK")
				return nil
			}
		case *redis.StringCmd:
			if strings.EqualFold(c.Name(), "get") {
				if h.getErr != nil {
					c.SetErr(h.getErr)
					return h.getErr
				}
				val, ok := h.data[c.Args()[1].(string)]
				if !ok {
					c.SetErr(redis.Nil)
					return redis.Nil
				}
				c.SetVal(val)
				return nil
			}
		case *redis.IntCmd:
			if strings.EqualFold(c.Name(), "del") {
				if h.delErr != nil {
					c.SetErr(h.delErr)
					return h.delErr
				}
				var deleted int64
				for _, arg := range c.Args()[1:] {
					k := arg.(string)
					if _, exists := h.data[k]; exists {
						delete(h.data, k)
						deleted++
					}
				}
				c.SetVal(deleted)
				return nil
			}
		}
		return next(ctx, cmd)
	}
}

func newTestRedisClient(t *testing.T, hook *fakeRedisHook) *redis.Client {
	t.Helper()
	rdb := redis.NewClient(&redis.Options{Addr: "127.0.0.1:0"})
	rdb.AddHook(hook)
	t.Cleanup(func() { _ = rdb.Close() })
	return rdb
}

func TestNewAPIKeyServiceRejectsNilRedis(t *testing.T) {
	if _, err := NewAPIKeyService(nil, zap.NewNop()); err == nil {
		t.Fatal("expected error when redis client is nil")
	}
}

func TestAPIKeyServiceGenerateAndParse(t *testing.T) {
	hook := &fakeRedisHook{}
	core, logs := observer.New(zap.DebugLevel)
	svc, err := NewAPIKeyService(newTestRedisClient(t, hook), zap.New(core))
	if err != nil {
		t.Fatal(err)
	}

	const secret = "test-secret-material"
	ctx := logger.WithRequestID(t.Context(), "req-apikey-1")

	apiKey, err := svc.GenerateAPIKey(ctx, secret, time.Hour)
	if err != nil {
		t.Fatalf("GenerateAPIKey failed: %v", err)
	}
	if !strings.HasPrefix(apiKey, "sk-") {
		t.Fatalf("expected sk- prefix, got %q", apiKey)
	}
	if hook.lastTTL != time.Hour {
		t.Fatalf("got TTL %v, want 1h", hook.lastTTL)
	}
	if len(hook.data) != 1 {
		t.Fatalf("expected 1 key stored in redis, got %d", len(hook.data))
	}
	storedKey, ok := hook.data[apiKeyRedisKey]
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
		if s, ok := v.(string); ok && (strings.Contains(s, apiKey) || strings.Contains(s, secret)) {
			t.Fatalf("sensitive value leaked in log field: %q", s)
		}
	}

	// 验证 ParseAPIKey 正常解析与未命中分支。
	valid, err := svc.ParseAPIKey(ctx, apiKey)
	if err != nil || !valid {
		t.Fatalf("ParseAPIKey got (%v, %v); want (true, nil)", valid, err)
	}
	if ok, err := svc.ParseAPIKey(ctx, "sk-not-exists"); err != nil || ok {
		t.Fatalf("missing key should return (false, nil), got (%v, %v)", ok, err)
	}
	if ok, err := svc.ParseAPIKey(ctx, "invalid-format"); err != nil || ok {
		t.Fatalf("invalid key format should return (false, nil), got (%v, %v)", ok, err)
	}

	// 参数非法时不应误删当前有效 API Key。
	if _, err := svc.GenerateAPIKey(ctx, "", 0); !errors.Is(err, ErrAPIKeySecretRequired) {
		t.Fatalf("expected ErrAPIKeySecretRequired, got %v", err)
	}
	if ok, err := svc.ParseAPIKey(ctx, apiKey); err != nil || !ok {
		t.Fatalf("invalid generate request must not delete existing api key: (%v, %v)", ok, err)
	}

	// 覆盖写入失败时，已有的 API Key 仍可用。
	hook.setErr = errors.New("redis rejected write")
	if _, err := svc.GenerateAPIKey(ctx, secret, 0); !errors.Is(err, hook.setErr) {
		t.Fatalf("expected redis set error, got %v", err)
	}
	hook.setErr = nil
	if ok, err := svc.ParseAPIKey(ctx, apiKey); err != nil || !ok {
		t.Fatalf("failed write must preserve the old api key: (%v, %v)", ok, err)
	}

	// 成功轮换后，旧 Key 失效，新 Key 使用本次请求的有效期。
	newAPIKey, err := svc.GenerateAPIKey(ctx, secret, 0)
	if err != nil {
		t.Fatalf("second GenerateAPIKey failed: %v", err)
	}
	if newAPIKey == apiKey {
		t.Fatal("expected regenerated api key to differ from old one")
	}
	if hook.lastTTL != 0 {
		t.Fatalf("expected no expiration after rotation, got TTL %v", hook.lastTTL)
	}
	if len(hook.data) != 1 {
		t.Fatalf("system must only keep 1 api key, got %d", len(hook.data))
	}
	if ok, err := svc.ParseAPIKey(ctx, apiKey); err != nil || ok {
		t.Fatalf("old api key must be invalid after rotation, got (%v, %v)", ok, err)
	}
	if ok, err := svc.ParseAPIKey(ctx, newAPIKey); err != nil || !ok {
		t.Fatalf("new api key must be valid after rotation, got (%v, %v)", ok, err)
	}
	// 显式删除后，当前 Key 失效；重复删除返回 deleted=false 且无报错。
	deleted, err := svc.Delete(ctx)
	if err != nil || !deleted {
		t.Fatalf("Delete got (%v, %v); want (true, nil)", deleted, err)
	}
	if ok, err := svc.ParseAPIKey(ctx, newAPIKey); err != nil || ok {
		t.Fatalf("deleted api key should be invalid, got (%v, %v)", ok, err)
	}
	deleted, err = svc.Delete(ctx)
	if err != nil || deleted {
		t.Fatalf("second Delete got (%v, %v); want (false, nil)", deleted, err)
	}
	if logs.FilterMessage("old api key deleted").Len() != 1 {
		t.Fatalf("expected one api key deletion log, got %v", logs.All())
	}
}

func TestAPIKeyServiceErrors(t *testing.T) {
	hook := &fakeRedisHook{setErr: errors.New("redis down"), getErr: errors.New("redis down")}
	svc, err := NewAPIKeyService(newTestRedisClient(t, hook), zap.NewNop())
	if err != nil {
		t.Fatal(err)
	}

	if _, err := svc.GenerateAPIKey(t.Context(), "", 0); !errors.Is(err, ErrAPIKeySecretRequired) {
		t.Fatalf("expected ErrAPIKeySecretRequired, got %v", err)
	}
	if _, err := svc.GenerateAPIKey(t.Context(), "secret", -time.Second); !errors.Is(err, ErrInvalidExpiration) {
		t.Fatalf("expected ErrInvalidExpiration, got %v", err)
	}
	if _, err := svc.GenerateAPIKey(t.Context(), "secret", 0); err == nil {
		t.Fatal("expected redis set error")
	}
	if _, err := svc.ParseAPIKey(t.Context(), "sk-demo"); err == nil {
		t.Fatal("expected redis get error")
	}

	hook.delErr = errors.New("redis del down")
	if deleted, err := svc.Delete(t.Context()); deleted || !errors.Is(err, hook.delErr) {
		t.Fatalf("Delete got (%v, %v); want (false, %v)", deleted, err, hook.delErr)
	}
}

// TestGetAPIKey 验证领取只读取数据，并区分缺失、过期、旧哈希和 Redis 故障。
func TestGetAPIKey(t *testing.T) {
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
			hook := &fakeRedisHook{data: map[string]string{}, getErr: tc.getErr, lastTTL: time.Hour}
			if tc.stored != "" {
				hook.data[apiKeyRedisKey] = tc.stored
			}
			svc, err := NewAPIKeyService(newTestRedisClient(t, hook), zap.NewNop())
			if err != nil {
				t.Fatal(err)
			}
			key, err := svc.GetAPIKey(t.Context())
			if !errors.Is(err, tc.wantErr) {
				t.Fatalf("GetAPIKey error: %v, want %v", err, tc.wantErr)
			}
			if tc.wantErr == nil && key != tc.stored {
				t.Fatal("returned key differs from stored key")
			}
			if tc.wantErr != nil && key != "" {
				t.Fatal("failed fetch returned a key")
			}
			if hook.lastTTL != time.Hour || hook.data[apiKeyRedisKey] != tc.stored {
				t.Fatal("fetch modified storage or expiration")
			}
		})
	}
}
