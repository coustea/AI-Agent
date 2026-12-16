// ratelimit_test.go 验证用户维度限流中间件的参数校验、身份要求与故障处理。
package middleware_test

import (
	"context"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	"github.com/coustea/ModelGate/internal/middleware"
	"github.com/coustea/ModelGate/internal/response"
	"github.com/coustea/ModelGate/internal/service"
	"github.com/gin-gonic/gin"
	"github.com/redis/go-redis/v9"
	"go.uber.org/zap"
	"go.uber.org/zap/zaptest/observer"
)

func init() {
	gin.SetMode(gin.TestMode)
}

func testRedisClient(t *testing.T, server *miniredis.Miniredis) *redis.Client {
	t.Helper()
	rdb := redis.NewClient(&redis.Options{Addr: server.Addr()})
	t.Cleanup(func() { _ = rdb.Close() })
	return rdb
}

func TestRateLimitInvalidArgsPanic(t *testing.T) {
	rdb := testRedisClient(t, miniredis.RunT(t))
	cases := []struct {
		name   string
		rdb    *redis.Client
		limit  int
		window time.Duration
	}{
		{name: "nil redis client", rdb: nil, limit: 10, window: time.Minute},
		{name: "zero limit", rdb: rdb, limit: 0, window: time.Minute},
		{name: "negative limit", rdb: rdb, limit: -1, window: time.Minute},
		{name: "zero window", rdb: rdb, limit: 10, window: 0},
		{name: "sub-millisecond window", rdb: rdb, limit: 10, window: 500 * time.Microsecond},
		{name: "negative window", rdb: rdb, limit: 10, window: -time.Second},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			defer func() {
				if recover() == nil {
					t.Fatalf("expected panic for %s", tc.name)
				}
			}()
			middleware.RateLimit(tc.rdb, tc.limit, tc.window, zap.NewNop())
		})
	}
}

func TestRateLimitRequiresIdentity(t *testing.T) {
	server := miniredis.RunT(t)
	engine := gin.New()
	forwarded := false
	engine.POST("/test", middleware.RateLimit(testRedisClient(t, server), 5, time.Minute, nil), func(c *gin.Context) {
		forwarded = true
		c.Status(http.StatusOK)
	})

	rec := httptest.NewRecorder()
	engine.ServeHTTP(rec, httptest.NewRequest(http.MethodPost, "/test", nil))
	if forwarded {
		t.Fatal("forwarded request without authenticated identity")
	}
	if rec.Code != http.StatusUnauthorized {
		t.Fatalf("got %d %s, want 401", rec.Code, rec.Body.String())
	}
	if len(server.Keys()) != 0 {
		t.Fatalf("rate limiter touched Redis without identity: %v", server.Keys())
	}
}

func identityAuth(identity service.Identity) gin.HandlerFunc {
	return middleware.APIKeyAuth(func(context.Context, string) (service.Identity, error) {
		return identity, nil
	}, zap.NewNop())
}

func testRequest() *http.Request {
	req := httptest.NewRequest(http.MethodPost, "/test", nil)
	req.Header.Set("Authorization", "Bearer test")
	return req
}

func newIdentityEngine(rdb *redis.Client, limit int, identity service.Identity, forwarded *atomic.Int32) *gin.Engine {
	engine := gin.New()
	engine.POST("/test",
		identityAuth(identity),
		response.UseOpenAIErrors,
		middleware.RateLimit(rdb, limit, time.Minute, zap.NewNop()),
		func(c *gin.Context) {
			if forwarded != nil {
				forwarded.Add(1)
			}
			c.Status(http.StatusOK)
		},
	)
	return engine
}

func TestRateLimitPerUserIndependent(t *testing.T) {
	server := miniredis.RunT(t)
	rdb := testRedisClient(t, server)
	var forwarded atomic.Int32

	alice := newIdentityEngine(rdb, 2, service.Identity{UserID: "user-a", Username: "alice", APIKeyID: 1}, &forwarded)
	aliceKey2 := newIdentityEngine(rdb, 2, service.Identity{UserID: "user-a", Username: "alice", APIKeyID: 2}, &forwarded)
	bob := newIdentityEngine(rdb, 2, service.Identity{UserID: "user-b", Username: "bob", APIKeyID: 3}, &forwarded)
	call := func(engine *gin.Engine) *httptest.ResponseRecorder {
		rec := httptest.NewRecorder()
		engine.ServeHTTP(rec, testRequest())
		return rec
	}

	// 同一用户的不同 Key 共用一个窗口，不同用户独立计数。
	if got := call(alice).Code; got != http.StatusOK {
		t.Fatalf("alice key1 first request: %d", got)
	}
	if got := call(aliceKey2).Code; got != http.StatusOK {
		t.Fatalf("alice key2 second request: %d", got)
	}
	rec := call(alice)
	if rec.Code != http.StatusTooManyRequests || rec.Header().Get("Retry-After") != "60" {
		t.Fatalf("unexpected limit response: %d %v %s", rec.Code, rec.Header(), rec.Body.String())
	}
	if want := `{"error":{"message":"rate limit exceeded","type":"rate_limit_error"}}`; rec.Body.String() != want {
		t.Fatalf("unexpected body: %s", rec.Body.String())
	}
	if got := call(aliceKey2).Code; got != http.StatusTooManyRequests {
		t.Fatalf("alice key2 must share quota: %d", got)
	}
	if got := call(bob).Code; got != http.StatusOK {
		t.Fatalf("bob must have independent quota: %d", got)
	}

	count, err := server.Get("ratelimit:user:user-a")
	if err != nil || count != "2" {
		t.Fatalf("unexpected alice counter: %q, %v", count, err)
	}
	if _, err := server.Get("ratelimit:user:user-b"); err != nil {
		t.Fatalf("missing bob counter: %v", err)
	}
	if forwarded.Load() != 3 {
		t.Fatalf("forwarded %d requests, want 3", forwarded.Load())
	}

	// 窗口过期后恢复额度，且计数器不会因超限请求延长。
	server.FastForward(61 * time.Second)
	if got := call(alice).Code; got != http.StatusOK {
		t.Fatalf("quota not restored after window: %d", got)
	}
}

func TestRateLimitConcurrentRequests(t *testing.T) {
	server := miniredis.RunT(t)
	rdb := testRedisClient(t, server)
	const limit = 6
	var forwarded atomic.Int32
	engines := []*gin.Engine{
		newIdentityEngine(rdb, limit, service.Identity{UserID: "user-a", Username: "alice"}, &forwarded),
		newIdentityEngine(rdb, limit, service.Identity{UserID: "user-a", Username: "alice"}, &forwarded),
	}
	var group sync.WaitGroup
	for i := range 24 {
		group.Go(func() {
			rec := httptest.NewRecorder()
			engines[i%2].ServeHTTP(rec, testRequest())
			if rec.Code != http.StatusOK && rec.Code != http.StatusTooManyRequests {
				t.Errorf("unexpected response: %d %s", rec.Code, rec.Body.String())
			}
		})
	}
	group.Wait()
	if forwarded.Load() != limit {
		t.Fatalf("forwarded %d requests, want %d", forwarded.Load(), limit)
	}
}

func TestRateLimitCorruptedCounterFailsClosed(t *testing.T) {
	server := miniredis.RunT(t)
	const redisKey = "ratelimit:user:user-a"
	if err := server.Set(redisKey, "not-a-number"); err != nil {
		t.Fatal(err)
	}
	server.SetTTL(redisKey, time.Minute)

	core, logs := observer.New(zap.ErrorLevel)
	engine := gin.New()
	forwarded := false
	engine.POST("/test",
		identityAuth(service.Identity{UserID: "user-a"}),
		response.UseOpenAIErrors,
		middleware.RateLimit(testRedisClient(t, server), 5, time.Minute, zap.New(core)),
		func(c *gin.Context) { forwarded = true; c.Status(http.StatusOK) },
	)
	rec := httptest.NewRecorder()
	engine.ServeHTTP(rec, testRequest())
	if forwarded || rec.Code != http.StatusServiceUnavailable {
		t.Fatalf("got forwarded=%v status=%d %s, want 503", forwarded, rec.Code, rec.Body.String())
	}
	entries := logs.FilterMessage("rate limit check failed").All()
	if len(entries) != 1 {
		t.Fatalf("expected 1 error log, got %v", entries)
	}
	errMsg, _ := entries[0].ContextMap()["error"].(string)
	if errMsg == "" || !strings.Contains(errMsg, "rate limit counter is not a number") {
		t.Fatalf("unexpected error log: %q", errMsg)
	}
}

func TestRateLimitCounterWithoutTTLRecovers(t *testing.T) {
	server := miniredis.RunT(t)
	const redisKey = "ratelimit:user:user-a"
	if err := server.Set(redisKey, "not-a-number"); err != nil {
		t.Fatal(err)
	}
	var forwarded atomic.Int32
	engine := newIdentityEngine(testRedisClient(t, server), 2, service.Identity{UserID: "user-a"}, &forwarded)
	rec := httptest.NewRecorder()
	engine.ServeHTTP(rec, testRequest())
	if rec.Code != http.StatusOK {
		t.Fatalf("got %d %s, want 200", rec.Code, rec.Body.String())
	}
	got, err := server.Get(redisKey)
	if err != nil || got != "1" || server.TTL(redisKey) <= 0 {
		t.Fatalf("expected counter reset to 1 with TTL, got %q ttl=%v err=%v", got, server.TTL(redisKey), err)
	}
}

func TestRateLimitRedisFailure(t *testing.T) {
	server := miniredis.RunT(t)
	rdb := testRedisClient(t, server)
	server.SetError("ERR redis down")
	var forwarded atomic.Int32
	engine := newIdentityEngine(rdb, 5, service.Identity{UserID: "user-a"}, &forwarded)
	rec := httptest.NewRecorder()
	engine.ServeHTTP(rec, testRequest())
	if rec.Code != http.StatusServiceUnavailable || forwarded.Load() != 0 {
		t.Fatalf("got %d %s forwarded=%d, want 503 and no forwarding", rec.Code, rec.Body.String(), forwarded.Load())
	}
}
