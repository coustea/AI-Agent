// ratelimit_test.go 验证限流中间件的参数校验和脏数据防御行为。
package middleware

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	"github.com/coustea/ModelGate/internal/response"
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
			RateLimit(tc.rdb, tc.limit, tc.window, zap.NewNop())
		})
	}
}

func TestRateLimitCorruptedCounterFailsClosed(t *testing.T) {
	server := miniredis.RunT(t)
	if err := server.Set(rateLimitRedisKey, "not-a-number"); err != nil {
		t.Fatal(err)
	}
	server.SetTTL(rateLimitRedisKey, time.Minute)

	core, logs := observer.New(zap.ErrorLevel)
	engine := gin.New()
	forwarded := false
	engine.POST("/test", response.UseOpenAIErrors, RateLimit(testRedisClient(t, server), 5, time.Minute, zap.New(core)), func(c *gin.Context) {
		forwarded = true
		c.Status(http.StatusOK)
	})

	rec := httptest.NewRecorder()
	engine.ServeHTTP(rec, httptest.NewRequest(http.MethodPost, "/test", nil))

	if forwarded {
		t.Fatal("forwarded request when counter was corrupted")
	}
	if rec.Code != http.StatusServiceUnavailable {
		t.Fatalf("got status %d %s, want 503", rec.Code, rec.Body.String())
	}
	entries := logs.FilterMessage("rate limit check failed").All()
	if len(entries) != 1 {
		t.Fatalf("expected 1 error log, got %v", entries)
	}
	errMsg, _ := entries[0].ContextMap()["error"].(string)
	if !strings.Contains(errMsg, "rate limit counter is not a number") {
		t.Fatalf("unexpected error log: %q", errMsg)
	}
}

func TestRateLimitCounterWithoutTTLRecovers(t *testing.T) {
	server := miniredis.RunT(t)
	if err := server.Set(rateLimitRedisKey, "not-a-number"); err != nil {
		t.Fatal(err)
	}

	engine := gin.New()
	engine.POST("/test", RateLimit(testRedisClient(t, server), 2, time.Minute, nil), func(c *gin.Context) {
		c.Status(http.StatusOK)
	})

	rec := httptest.NewRecorder()
	engine.ServeHTTP(rec, httptest.NewRequest(http.MethodPost, "/test", nil))

	if rec.Code != http.StatusOK {
		t.Fatalf("got status %d %s, want 200", rec.Code, rec.Body.String())
	}
	got, err := server.Get(rateLimitRedisKey)
	if err != nil || got != "1" {
		t.Fatalf("expected counter reset to 1, got %q (err=%v)", got, err)
	}
	if server.TTL(rateLimitRedisKey) <= 0 {
		t.Fatal("expected TTL to be restored")
	}
}

func TestRateLimitNilLoggerHandlesError(t *testing.T) {
	server := miniredis.RunT(t)
	rdb := testRedisClient(t, server)
	server.SetError("ERR redis down")

	engine := gin.New()
	engine.POST("/test", RateLimit(rdb, 5, time.Minute, nil), func(c *gin.Context) {
		c.Status(http.StatusOK)
	})

	rec := httptest.NewRecorder()
	engine.ServeHTTP(rec, httptest.NewRequest(http.MethodPost, "/test", nil))

	if rec.Code != http.StatusServiceUnavailable {
		t.Fatalf("got status %d %s, want 503", rec.Code, rec.Body.String())
	}
}
