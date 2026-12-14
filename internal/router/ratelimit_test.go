// ratelimit_test.go 通过正式路由和 Redis 脚本验证认证、限流和转发的顺序。
package router

import (
	"net/http"
	"net/http/httptest"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	"github.com/coustea/ModelGate/internal/middleware"
	"github.com/coustea/ModelGate/internal/redistest"
	"github.com/coustea/ModelGate/internal/service"
	"github.com/redis/go-redis/v9"
	"go.uber.org/zap"
)

// redisClient 创建随测试结束自动关闭的 Redis 客户端。
func redisClient(t *testing.T, server *miniredis.Miniredis) *redis.Client {
	t.Helper()
	client := redis.NewClient(&redis.Options{Addr: server.Addr()})
	t.Cleanup(func() { _ = client.Close() })
	return client
}

// limitedRouter 为每个网关实例创建独立连接池，认证和限流共用一台测试 Redis。
func limitedRouter(t *testing.T, server *miniredis.Miniredis, limit int, upstream http.Handler) http.Handler {
	t.Helper()
	client := redisClient(t, server)
	log := zap.NewNop()
	keys, err := service.NewAPIKeyService(client, testSecret, log)
	if err != nil {
		t.Fatal(err)
	}
	rateLimit := middleware.RateLimit(client, limit, time.Minute, log)
	proxies := map[string]http.Handler{"a": upstream, "b": upstream}
	return New(keys, testAdminKey, rateLimit, proxies, log)
}

// chatRequest 模拟不同客户端向指定供应商发送模型请求。
func chatRequest(engine http.Handler, key, provider, addr string) *httptest.ResponseRecorder {
	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", nil)
	req.RemoteAddr = addr
	req.Header.Set("Authorization", "Bearer "+key)
	req.Header.Set("X-Provider", provider)
	rec := httptest.NewRecorder()
	engine.ServeHTTP(rec, req)
	return rec
}

// TestRateLimitSharedWindow 验证不同 IP 和供应商共用一个限流窗口。
func TestRateLimitSharedWindow(t *testing.T) {
	server := miniredis.RunT(t)
	if err := server.Set(currentKey, testAPIKey); err != nil {
		t.Fatal(err)
	}
	forwarded := 0
	engine := limitedRouter(t, server, 2, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		forwarded++
		w.WriteHeader(http.StatusOK)
	}))
	request := func(key, provider, addr string, want int) *httptest.ResponseRecorder {
		t.Helper()
		rec := chatRequest(engine, key, provider, addr)
		if rec.Code != want {
			t.Fatalf("got %d %s, want %d", rec.Code, rec.Body.String(), want)
		}
		return rec
	}

	// 认证失败不创建计数器，认证成功后即使供应商不存在也占用一次额度。
	request("sk-wrong", "a", "192.0.2.1:80", 401)
	if len(server.Keys()) != 1 {
		t.Fatal("failed authentication touched the rate limiter")
	}
	request(testAPIKey, "a", "192.0.2.1:80", 200)
	server.FastForward(10500 * time.Millisecond)
	request(testAPIKey, "missing", "192.0.2.2:80", 404)
	rec := request(testAPIKey, "b", "192.0.2.3:80", 429)
	if rec.Header().Get("Retry-After") != "50" || rec.Body.String() != `{"error":{"message":"rate limit exceeded","type":"rate_limit_error"}}` {
		t.Fatalf("unexpected limit response: %v %s", rec.Header(), rec.Body.String())
	}

	// Redis 只保存当前 Key 和一个全局计数器，超限请求不再累加。
	count, err := server.Get("ratelimit:count")
	if err != nil || count != "2" || len(server.Keys()) != 2 || forwarded != 1 {
		t.Fatalf("unexpected count=%q, err=%v, keys=%d, forwarded=%d", count, err, len(server.Keys()), forwarded)
	}

	// 被拒绝的请求不会推迟窗口结束时间。
	server.FastForward(49500 * time.Millisecond)
	request(testAPIKey, "b", "192.0.2.3:80", 200)
}

// TestRateLimitConcurrentGateways 验证多个网关并发处理请求时不会超发额度。
func TestRateLimitConcurrentGateways(t *testing.T) {
	server := miniredis.RunT(t)
	if err := server.Set(currentKey, testAPIKey); err != nil {
		t.Fatal(err)
	}
	const limit = 6
	var forwarded atomic.Int32
	upstream := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		forwarded.Add(1)
		w.WriteHeader(http.StatusOK)
	})
	gateways := []http.Handler{limitedRouter(t, server, limit, upstream), limitedRouter(t, server, limit, upstream)}
	// 两个实例交替接收请求，放行总数应等于全局上限。
	var group sync.WaitGroup
	for i := range 24 {
		group.Go(func() {
			rec := chatRequest(gateways[i%2], testAPIKey, "a", "192.0.2.1:80")
			if rec.Code != 200 && rec.Code != 429 {
				t.Errorf("unexpected response: %d %s", rec.Code, rec.Body.String())
			}
		})
	}
	group.Wait()
	if got := forwarded.Load(); got != limit {
		t.Fatalf("forwarded %d requests, want %d", got, limit)
	}
}

// TestRateLimitRedisFailureStopsForwarding 验证限流失败时返回 503 并停止转发。
func TestRateLimitRedisFailureStopsForwarding(t *testing.T) {
	server := miniredis.RunT(t)
	client := redisClient(t, server)
	// 让认证正常通过，仅模拟限流脚本执行失败。
	server.SetError("ERR script unavailable")
	log := zap.NewNop()
	store := &redistest.Store{Data: map[string]string{currentKey: testAPIKey}}
	keys, err := service.NewAPIKeyService(store.Client(t), testSecret, log)
	if err != nil {
		t.Fatal(err)
	}
	limit := middleware.RateLimit(client, 60, time.Minute, log)
	upstream := http.HandlerFunc(func(http.ResponseWriter, *http.Request) {
		t.Error("forwarded request after rate limiter failure")
	})
	engine := New(keys, testAdminKey, limit, map[string]http.Handler{"a": upstream}, log)
	rec := chatRequest(engine, testAPIKey, "a", "192.0.2.1:80")
	if rec.Code != 503 || rec.Body.String() != `{"error":{"message":"rate limiter unavailable","type":"internal_error"}}` {
		t.Fatalf("unexpected response: %d %s", rec.Code, rec.Body.String())
	}
}
