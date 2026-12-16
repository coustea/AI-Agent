// ratelimit_test.go 通过正式路由验证用户维度限流、Key 共享额度与故障处理。
package router_test

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/coustea/ModelGate/internal/middleware"
	"github.com/coustea/ModelGate/internal/router"
	"go.uber.org/zap"
)

func chatRequest(engine http.Handler, key, provider string) *httptest.ResponseRecorder {
	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{"model":"a-model","messages":[{"role":"user","content":"hi"}]}`))
	req.Header.Set("Authorization", "Bearer "+key)
	_ = provider
	rec := httptest.NewRecorder()
	engine.ServeHTTP(rec, req)
	return rec
}

func TestRateLimitPerUserSharedAcrossKeys(t *testing.T) {
	var forwarded atomic.Int32
	upstream := http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		forwarded.Add(1)
		w.WriteHeader(http.StatusOK)
	})
	env := newTestEnv(t, 2, map[string]http.Handler{"a": upstream}, zap.NewNop())
	env.addUser(userAlice, "alice", 1)
	env.addUser(userBob, "bob", 1)
	aliceKey1, _ := env.createKey(userAlice, "alice-1", 0)
	aliceKey2, _ := env.createKey(userAlice, "alice-2", 0)
	bobKey, _ := env.createKey(userBob, "bob-1", 0)

	// 认证失败不创建计数器和额度。
	if rec := chatRequest(env.engine, "mg_"+strings.Repeat("A", 43), "a"); rec.Code != http.StatusUnauthorized {
		t.Fatalf("invalid key: %d %s", rec.Code, rec.Body.String())
	}
	if len(env.redis.Keys()) != 0 {
		t.Fatalf("failed authentication touched rate limiter: %v", env.redis.Keys())
	}

	// 同一用户的两个 Key 共用 2 次额度。
	if rec := chatRequest(env.engine, aliceKey1, "a"); rec.Code != http.StatusOK {
		t.Fatalf("alice key1 first: %d %s", rec.Code, rec.Body.String())
	}
	if rec := chatRequest(env.engine, aliceKey2, "a"); rec.Code != http.StatusOK {
		t.Fatalf("alice key2 first: %d %s", rec.Code, rec.Body.String())
	}
	rec := chatRequest(env.engine, aliceKey1, "a")
	if rec.Code != http.StatusTooManyRequests {
		t.Fatalf("alice over limit: %d %s", rec.Code, rec.Body.String())
	}
	const wantBody = `{"error":{"message":"rate limit exceeded","type":"rate_limit_error"}}`
	if rec.Body.String() != wantBody {
		t.Fatalf("unexpected 429 body: %s", rec.Body.String())
	}
	retryAfter := rec.Header().Get("Retry-After")
	if retryAfter == "" || retryAfter > "60" {
		t.Fatalf("unexpected Retry-After: %q", retryAfter)
	}
	if rec := chatRequest(env.engine, aliceKey2, "a"); rec.Code != http.StatusTooManyRequests {
		t.Fatalf("alice key2 must share quota: %d", rec.Code)
	}

	count, err := env.redis.Get("ratelimit:user:" + userAlice)
	if err != nil || count != "2" {
		t.Fatalf("unexpected alice counter: %q %v", count, err)
	}

	// 不同用户拥有独立额度。
	if rec := chatRequest(env.engine, bobKey, "a"); rec.Code != http.StatusOK {
		t.Fatalf("bob request: %d %s", rec.Code, rec.Body.String())
	}
	if forwarded.Load() != 3 {
		t.Fatalf("forwarded %d requests, want 3", forwarded.Load())
	}

	// 窗口过期后恢复额度。
	env.redis.FastForward(61 * time.Second)
	if rec := chatRequest(env.engine, aliceKey1, "a"); rec.Code != http.StatusOK {
		t.Fatalf("quota not restored: %d %s", rec.Code, rec.Body.String())
	}
}

func TestRateLimitConcurrentGateways(t *testing.T) {
	const limit = 6
	var forwarded atomic.Int32
	upstream := http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		forwarded.Add(1)
		w.WriteHeader(http.StatusOK)
	})
	env := newTestEnv(t, limit, map[string]http.Handler{"a": upstream}, zap.NewNop())
	env.addUser(userAlice, "alice", 1)
	key, _ := env.createKey(userAlice, "concurrent", 0)

	second := router.New(env.auth, env.keys, middleware.RateLimit(env.rdb, limit, time.Minute, zap.NewNop()), map[string]http.Handler{"a": upstream}, env.tokens, env.usage, zap.NewNop())
	engines := []http.Handler{env.engine, second}

	var group sync.WaitGroup
	for i := range 24 {
		group.Go(func() {
			rec := chatRequest(engines[i%2], key, "a")
			if rec.Code != http.StatusOK && rec.Code != http.StatusTooManyRequests {
				t.Errorf("unexpected response: %d %s", rec.Code, rec.Body.String())
			}
		})
	}
	group.Wait()
	if got := forwarded.Load(); got != limit {
		t.Fatalf("forwarded %d requests, want %d", got, limit)
	}
}

func TestRateLimitRedisFailureStopsForwarding(t *testing.T) {
	var forwarded atomic.Int32
	upstream := http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		forwarded.Add(1)
		w.WriteHeader(http.StatusOK)
	})
	env := newTestEnv(t, 60, map[string]http.Handler{"a": upstream}, zap.NewNop())
	env.addUser(userAlice, "alice", 1)
	key, _ := env.createKey(userAlice, "redis-failure", 0)

	env.redis.SetError("ERR script unavailable")
	rec := chatRequest(env.engine, key, "a")
	const want = `{"error":{"message":"rate limiter unavailable","type":"internal_error"}}`
	if rec.Code != http.StatusServiceUnavailable || rec.Body.String() != want {
		t.Fatalf("unexpected response: %d %s", rec.Code, rec.Body.String())
	}
	if forwarded.Load() != 0 {
		t.Fatal("forwarded request after rate limiter failure")
	}
}
