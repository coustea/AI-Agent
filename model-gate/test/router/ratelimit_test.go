// ratelimit_test.go 通过正式路由验证用户维度限流：同一用户多把 Key 共享额度、不同用户隔离、
// 窗口过期恢复、多网关实例共享 Redis 计数，以及 Redis 故障时 fail-closed 停止转发。
package router_test

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/coustea/ModelGate/internal/provider"
	redisrepo "github.com/coustea/ModelGate/internal/repository/redis"
	"github.com/coustea/ModelGate/internal/router"
	"github.com/coustea/ModelGate/internal/service"
	"go.uber.org/zap"
)

// chatRequest 以固定 NVIDIA 测试模型非流式请求体调用给定路由 Handler，key 为请求认证使用的 API Key 明文，
// 返回同步执行后的响应记录器，供调用方断言状态码、限流体与 Retry-After 等响应头。
func chatRequest(engine http.Handler, key string) *httptest.ResponseRecorder {
	// 固定 NVIDIA 测试模型请求体，避免模型路由与采样参数干扰纯限流断言。
	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{"model":"`+testNVIDIAModel+`","reasoning":"off","messages":[{"role":"user","content":"hi"}]}`))
	// 认证由 Bearer API Key 完成，限流计数维度来自认证后解析出的用户 ID。
	req.Header.Set("Authorization", "Bearer "+key)
	rec := httptest.NewRecorder()
	// 同步执行路由，响应完整写入 recorder 后由调用方检查。
	engine.ServeHTTP(rec, req)
	return rec
}

// TestRateLimitPerUserCountsKeysOfSameUserTogether 验证同一用户的多把 API Key 共享限流额度、
// 不同用户额度隔离、认证失败不写入计数器，以及一分钟窗口过期后额度恢复。
func TestRateLimitPerUserCountsKeysOfSameUserTogether(t *testing.T) {
	// 记录真正转发到上游的请求数，用于确认 429 与 401 请求未触达供应商。
	var forwarded atomic.Int32
	upstream := http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		forwarded.Add(1)
		w.WriteHeader(http.StatusOK)
	})
	// 限流阈值设为 2，窗口内同一用户仅允许转发两次。
	env := newTestEnv(t, 2, map[string]http.Handler{provider.NVIDIA: upstream}, zap.NewNop())
	// 为 Alice 创建两把 Key、为 Bob 创建一把 Key，检验按 user 维度聚合。
	aliceKey1, _ := env.createKey(userAlice, "alice-1", 0)
	aliceKey2, _ := env.createKey(userAlice, "alice-2", 0)
	bobKey, _ := env.createKey(userBob, "bob-1", 0)

	// 认证失败不创建计数器和额度。
	if rec := chatRequest(env.engine, "mg_"+strings.Repeat("A", 43)); rec.Code != http.StatusUnauthorized {
		t.Fatalf("invalid key: %d %s", rec.Code, rec.Body.String())
	}
	// miniredis 中不得出现任何限流键，保证失败认证不消耗 Redis 额度。
	if len(env.redis.Keys()) != 0 {
		t.Fatalf("failed authentication touched rate limiter: %v", env.redis.Keys())
	}

	// 同一用户的请求计入同一限流窗口。
	if rec := chatRequest(env.engine, aliceKey1); rec.Code != http.StatusOK {
		t.Fatalf("alice key1 first: %d %s", rec.Code, rec.Body.String())
	}
	// 换用同一用户的第二把 Key，仍计入同一用户计数窗口。
	if rec := chatRequest(env.engine, aliceKey2); rec.Code != http.StatusOK {
		t.Fatalf("alice key2 first: %d %s", rec.Code, rec.Body.String())
	}
	// 同一用户第三个请求超过额度 2，应被限流拒绝。
	rec := chatRequest(env.engine, aliceKey1)
	if rec.Code != http.StatusTooManyRequests {
		t.Fatalf("alice over limit: %d %s", rec.Code, rec.Body.String())
	}
	// 限流错误使用 OpenAI 风格固定错误体，不泄漏内部计数细节。
	const wantBody = `{"error":{"message":"rate limit exceeded","type":"rate_limit_error"}}`
	if rec.Body.String() != wantBody {
		t.Fatalf("unexpected 429 body: %s", rec.Body.String())
	}
	// Retry-After 表示当前窗口剩余时间，应存在且不超过 60 秒窗口。
	retryAfter := rec.Header().Get("Retry-After")
	if retryAfter == "" || retryAfter > "60" {
		t.Fatalf("unexpected Retry-After: %q", retryAfter)
	}
	// 被拒后再次使用 Alice 第二把 Key 仍为 429，证明拒绝请求不额外扣减额度。
	if rec := chatRequest(env.engine, aliceKey2); rec.Code != http.StatusTooManyRequests {
		t.Fatalf("alice key2 must share quota: %d", rec.Code)
	}

	// Redis 计数键以用户 ID 为维度，值等于本窗口已放行的 2 次请求。
	count, err := env.redis.Get("ratelimit:user:" + userAlice)
	if err != nil || count != "2" {
		t.Fatalf("unexpected alice counter: %q %v", count, err)
	}
	// 不同用户拥有独立额度。
	if rec := chatRequest(env.engine, bobKey); rec.Code != http.StatusOK {
		t.Fatalf("bob request: %d %s", rec.Code, rec.Body.String())
	}
	// Alice 两次成功加上 Bob 一次，共 3 次转发到上游。
	if forwarded.Load() != 3 {
		t.Fatalf("forwarded %d requests, want 3", forwarded.Load())
	}

	// 窗口过期后恢复额度。
	// 通过 miniredis 快进 61 秒越过一分钟窗口，模拟限流计数 TTL 过期。
	env.redis.FastForward(61 * time.Second)
	if rec := chatRequest(env.engine, aliceKey1); rec.Code != http.StatusOK {
		t.Fatalf("quota not restored: %d %s", rec.Code, rec.Body.String())
	}
}

// TestRateLimitConcurrentGateways 验证两个独立 Gateway 实例共享同一 Redis 限流存储时，
// 24 个并发请求跨实例竞争总额度为 6 的窗口，最终仅放行 6 次转发，其余响应均为 429。
func TestRateLimitConcurrentGateways(t *testing.T) {
	// 并发阈值设为 6，便于在 24 个请求中观察跨实例竞争与超发风险。
	const limit = 6
	var forwarded atomic.Int32
	upstream := http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		forwarded.Add(1)
		w.WriteHeader(http.StatusOK)
	})
	env := newTestEnv(t, limit, map[string]http.Handler{provider.NVIDIA: upstream}, zap.NewNop())
	key, _ := env.createKey(userAlice, "concurrent", 0)

	// 第二实例共享同一 SQLite 与 miniredis，仅拥有独立的仓储与路由对象，模拟多副本部署。
	secondSelection, err := redisrepo.NewModelSelectionRepository(env.rdb)
	if err != nil {
		t.Fatal(err)
	}
	secondGateway, err := service.NewModelService(env.registry, env.proxies, env.usage, secondSelection, 0.05, zap.NewNop())
	if err != nil {
		t.Fatal(err)
	}
	secondLimitStore, err := redisrepo.NewRateLimitRepository(env.rdb, limit, time.Minute)
	if err != nil {
		t.Fatal(err)
	}
	second := router.New(env.auth, env.keys, env.usageService, secondGateway, secondLimitStore, zap.NewNop())
	// 奇偶请求轮流命中两个引擎，确保限流竞争发生在共享 Redis 存储上。
	engines := []http.Handler{env.engine, second}

	var group sync.WaitGroup
	// 24 个 goroutine 并发请求；每响应只允许 200 或 429，任何 5xx 都说明脚本或并发协调异常。
	for i := range 24 {
		group.Go(func() {
			rec := chatRequest(engines[i%2], key)
			if rec.Code != http.StatusOK && rec.Code != http.StatusTooManyRequests {
				t.Errorf("unexpected response: %d %s", rec.Code, rec.Body.String())
			}
		})
	}
	group.Wait()
	// 无论竞争顺序如何，总转发数必须等于 limit，证明计数原子且未超发。
	if got := forwarded.Load(); got != limit {
		t.Fatalf("forwarded %d requests, want %d", got, limit)
	}
}

// TestRateLimitRedisFailureStopsForwarding 验证限流 Redis 执行失败时网关 fail-closed，
// 返回 503 固定错误体且绝不转发上游请求。
func TestRateLimitRedisFailureStopsForwarding(t *testing.T) {
	var forwarded atomic.Int32
	upstream := http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		forwarded.Add(1)
		w.WriteHeader(http.StatusOK)
	})
	env := newTestEnv(t, 60, map[string]http.Handler{provider.NVIDIA: upstream}, zap.NewNop())
	key, _ := env.createKey(userAlice, "redis-failure", 0)

	// 注入脚本执行错误，模拟 Redis 不可用导致限流计数失败。
	env.redis.SetError("ERR script unavailable")
	rec := chatRequest(env.engine, key)
	// 限流不可用统一返回 503 internal_error，调用方可据此重试。
	const want = `{"error":{"message":"rate limiter unavailable","type":"internal_error"}}`
	// 依赖限流的接口在无法判定额度时不得放行，状态码与错误体均需匹配。
	if rec.Code != http.StatusServiceUnavailable || rec.Body.String() != want {
		t.Fatalf("unexpected response: %d %s", rec.Code, rec.Body.String())
	}
	// fail-closed 核心契约：限流失败时上游转发次数必须为 0。
	if forwarded.Load() != 0 {
		t.Fatal("forwarded request after rate limiter failure")
	}
}
