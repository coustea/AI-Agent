// ratelimit_test.go 验证用户维度限流模块：Redis 固定窗口仓储的构造参数校验、
// RateLimit 中间件的认证身份要求、按 user_id 共享配额与隔离、并发原子计数、
// 窗口过期恢复及存储异常时的失败关闭契约。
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
	redisrepo "github.com/coustea/ModelGate/internal/repository/redis"
	"github.com/coustea/ModelGate/internal/response"
	"github.com/coustea/ModelGate/internal/service"
	"github.com/gin-gonic/gin"
	"github.com/redis/go-redis/v9"
	"go.uber.org/zap"
	"go.uber.org/zap/zaptest/observer"
)

// init 将 Gin 切到测试模式，避免 httptest 请求输出调试路由日志与控制符。
func init() {
	gin.SetMode(gin.TestMode)
}

// testRedisClient 创建指向 miniredis 实例的真实 go-redis 客户端，
// 并注册测试结束时关闭连接以释放后台资源。
func testRedisClient(t *testing.T, server *miniredis.Miniredis) *redis.Client {
	t.Helper()
	// 使用 miniredis 地址构造真实客户端，使仓储执行完整命令与 Lua 脚本路径。
	rdb := redis.NewClient(&redis.Options{Addr: server.Addr()})
	// 测试清理阶段关闭客户端，避免每个用例泄漏连接与后台 goroutine。
	t.Cleanup(func() { _ = rdb.Close() })
	return rdb
}

// TestRateLimitRepositoryRequiresClient 验证 NewRateLimitRepository 在客户端缺失、
// 额度非正或窗口不足 1ms 时拒绝构造，防止非法配置在运行期绕过限流。
func TestRateLimitRepositoryRequiresClient(t *testing.T) {
	// nil 客户端必须在构造期立即报错，避免产生首次 Allow 才 panic 的仓储。
	if _, err := redisrepo.NewRateLimitRepository(nil, 10, time.Minute); err == nil {
		t.Fatal("expected error when redis client is nil")
	}
	// 用 miniredis 提供可用客户端，确保后续失败只来自额度或窗口校验而非连接。
	server := miniredis.RunT(t)
	rdb := testRedisClient(t, server)
	// 表驱动覆盖零/负额度与零/负/亚毫秒窗口，这些都是构造边界上的非法参数。
	for _, tc := range []struct {
		name   string
		limit  int
		window time.Duration
	}{
		// 额度为 0 会被 Lua 空窗口分支视为可放行，因此构造期必须拒绝。
		{"zero limit", 0, time.Minute},
		// 负额度不具备限流语义，同样必须作为非法参数拒绝。
		{"negative limit", -1, time.Minute},
		// 零窗口无法设置有效 Redis PX，构造期必须拒绝。
		{"zero window", 10, 0},
		// 负时间窗口不能形成固定窗口，构造期必须拒绝。
		{"negative window", 10, -time.Second},
		// 亚毫秒窗口经 Milliseconds() 取整为 0，也必须拒绝以避免 TTL 失效。
		{"sub-millisecond window", 10, time.Microsecond},
	} {
		t.Run(tc.name, func(t *testing.T) {
			// 任一非法参数被接受都会破坏上限语义（空窗口先放行一次）、产生无效窗口或首次 Allow panic，失败信息需打印入参便于定位。
			if _, err := redisrepo.NewRateLimitRepository(rdb, tc.limit, tc.window); err == nil {
				t.Fatalf("expected constructor to reject limit=%d window=%s", tc.limit, tc.window)
			}
		})
	}
}

// rateLimitMiddleware 用 Redis 仓储构造真实 RateLimit 中间件，
// 将传入额度、窗口与基础日志器接入测试路由，构造失败直接终止测试。
func rateLimitMiddleware(t *testing.T, rdb *redis.Client, limit int, window time.Duration, baseLog *zap.Logger) gin.HandlerFunc {
	t.Helper()
	// 通过公开构造函数创建仓储，使测试装配与生产参数校验路径保持一致。
	store, err := redisrepo.NewRateLimitRepository(rdb, limit, window)
	if err != nil {
		// 构造失败直接终止测试，避免路由使用无效仓储导致后续断言失真。
		t.Fatal(err)
	}
	// baseLog 原样传给中间件，nil 时由其回退默认日志器。
	return middleware.RateLimit(store, baseLog)
}

// TestRateLimitRequiresIdentity 验证缺少认证身份的请求在限流前被拒绝：
// 返回 401、不进入下游处理器，也不访问 Redis 计数器。
func TestRateLimitRequiresIdentity(t *testing.T) {
	server := miniredis.RunT(t)
	// 构造仅含 OpenAI 错误格式与限流中间件的路由，直接暴露身份缺失路径。
	engine := gin.New()
	// 标记下游处理器是否被调用，用于证明未认证请求不会被转发。
	forwarded := false
	// 路由不挂载 APIKeyAuth，使请求上下文不存在认证身份；若进入处理器则记录 forwarded。
	engine.POST("/test", response.UseOpenAIErrors, rateLimitMiddleware(t, testRedisClient(t, server), 5, time.Minute, nil), func(c *gin.Context) {
		forwarded = true
		c.Status(http.StatusOK)
	})

	// 发起无 Authorization、无身份上下文的空请求体 POST /test。
	rec := httptest.NewRecorder()
	engine.ServeHTTP(rec, httptest.NewRequest(http.MethodPost, "/test", nil))
	// 未认证请求必须被限流中间件中止，不能进入下游处理器。
	if forwarded {
		t.Fatal("forwarded request without authenticated identity")
	}
	// 身份缺失按认证语义返回 401，而不是 429 或 503。
	if rec.Code != http.StatusUnauthorized {
		t.Fatalf("got %d %s, want 401", rec.Code, rec.Body.String())
	}
	// 认证失败前不得访问 Redis，否则匿名流量可耗尽额度或探测存储。
	if len(server.Keys()) != 0 {
		t.Fatalf("rate limiter touched Redis without identity: %v", server.Keys())
	}
}

// identityAuth 返回测试用 APIKeyAuth 中间件，
// 将固定 service.Identity 注入请求上下文而跳过真实密钥查询。
func identityAuth(identity service.Identity) gin.HandlerFunc {
	// 验证函数忽略请求参数并直接返回预置身份，使用 nop 日志避免测试噪声。
	return middleware.APIKeyAuth(func(context.Context, string) (service.Identity, error) {
		return identity, nil
	}, zap.NewNop())
}

// testRequest 构造带占位 Bearer 头的 POST /test 请求，满足 APIKeyAuth 的入口形态。
func testRequest() *http.Request {
	req := httptest.NewRequest(http.MethodPost, "/test", nil)
	// 写入任意 Bearer 令牌；identityAuth 不校验该值，仅用于依次经过认证中间件。
	req.Header.Set("Authorization", "Bearer test")
	return req
}

// newIdentityEngine 按生产顺序组装测试路由：OpenAI 错误格式、固定身份认证、
// 真实 RateLimit 中间件与下游处理器；forwarded 非 nil 时在每个进入下游的请求上原子递增。
func newIdentityEngine(t *testing.T, rdb *redis.Client, limit int, identity service.Identity, forwarded *atomic.Int32) *gin.Engine {
	t.Helper()
	// 每次调用创建独立路由实例，但共享传入 Redis 与用户身份以验证跨实例配额。
	engine := gin.New()
	// 固定身份之后接入 1 分钟窗口限流器，完整走真实仓储与 Lua 脚本。
	engine.POST("/test",
		response.UseOpenAIErrors,
		identityAuth(identity),
		rateLimitMiddleware(t, rdb, limit, time.Minute, zap.NewNop()),
		func(c *gin.Context) {
			if forwarded != nil {
				// 仅在成功越过限流后进入此处，原子累加放行次数。
				forwarded.Add(1)
			}
			c.Status(http.StatusOK)
		},
	)
	return engine
}

// TestRateLimitPerUserIndependent 验证按 user_id 共享配额：同一用户不同 API Key 共用计数、
// 不同用户相互隔离，并核对 429 响应格式、Retry-After、Redis 键值与窗口过期恢复。
func TestRateLimitPerUserIndependent(t *testing.T) {
	server := miniredis.RunT(t)
	rdb := testRedisClient(t, server)
	// 三个路由共享同一 Redis 与原子放行计数，模拟同一用户双 Key 及另一用户访问。
	var forwarded atomic.Int32

	// alice 的两个路由使用不同 APIKeyID 但相同 UserID，应共同消耗 ratelimit:user:user-a 额度。
	alice := newIdentityEngine(t, rdb, 2, service.Identity{UserID: "user-a", APIKeyID: 1}, &forwarded)
	// 第二个 Key 仍属于 user-a，用于证明配额不按 API Key 拆分。
	aliceKey2 := newIdentityEngine(t, rdb, 2, service.Identity{UserID: "user-a", APIKeyID: 2}, &forwarded)
	// bob 使用独立 UserID，应写入自己的计数键且不受 alice 额度耗尽影响。
	bob := newIdentityEngine(t, rdb, 2, service.Identity{UserID: "user-b", APIKeyID: 3}, &forwarded)
	// 统一通过带 Bearer 头的请求调用路由，返回完整响应以便检查状态、响应头与正文。
	call := func(engine *gin.Engine) *httptest.ResponseRecorder {
		rec := httptest.NewRecorder()
		engine.ServeHTTP(rec, testRequest())
		return rec
	}

	// 同一用户的不同 Key 计入同一窗口，不同用户独立计数。
	// alice 第一个请求消耗额度 2 中的第 1 次，应放行返回 200。
	if got := call(alice).Code; got != http.StatusOK {
		t.Fatalf("alice key1 first request: %d", got)
	}
	// aliceKey2 请求消耗同一窗口中的第 2 次额度，仍应放行返回 200。
	if got := call(aliceKey2).Code; got != http.StatusOK {
		t.Fatalf("alice key2 second request: %d", got)
	}
	// alice 第三次请求超过额度 2 应被 429 拒绝，Retry-After 为窗口剩余整秒 60。
	rec := call(alice)
	if rec.Code != http.StatusTooManyRequests || rec.Header().Get("Retry-After") != "60" {
		// 429 缺少 Retry-After 或值错误会让客户端无法正确等待窗口结束。
		t.Fatalf("unexpected limit response: %d %v %s", rec.Code, rec.Header(), rec.Body.String())
	}
	// 429 正文必须使用统一 OpenAI 错误信封，确保客户端按既定协议解析限流错误。
	if want := `{"error":{"message":"rate limit exceeded","type":"rate_limit_error"}}`; rec.Body.String() != want {
		// 错误信封字段名或措辞漂移会破坏客户端兼容性。
		t.Fatalf("unexpected body: %s", rec.Body.String())
	}
	// 额度耗尽后 alice 的第二个 Key 同样被拒，证明计数按 user 而非 API Key 维度。
	if got := call(aliceKey2).Code; got != http.StatusTooManyRequests {
		t.Fatalf("alice key2 must share quota: %d", got)
	}
	// bob 首个请求正常返回 200，证明不同用户计数彼此独立。
	if got := call(bob).Code; got != http.StatusOK {
		t.Fatalf("bob must have independent quota: %d", got)
	}

	// 回读 Redis 键确认 alice 计数恰好为 2，超限请求未继续递增或误写到其他键。
	count, err := server.Get("ratelimit:user:user-a")
	if err != nil || count != "2" {
		// 计数不是 2 说明共享 Key 或超限处理有误，缺失该键会导致后续额度判断失效。
		t.Fatalf("unexpected alice counter: %q, %v", count, err)
	}
	// bob 的独立键必须存在，确认其请求记入自身窗口而非共享 alice 的键。
	if _, err := server.Get("ratelimit:user:user-b"); err != nil {
		t.Fatalf("missing bob counter: %v", err)
	}
	// 两个 alice 请求加一个 bob 请求共 3 次进入下游，429 请求不得被转发。
	if forwarded.Load() != 3 {
		t.Fatalf("forwarded %d requests, want 3", forwarded.Load())
	}

	// 窗口过期后恢复额度：快进 61 秒超过 1 分钟窗口，旧计数键应自动过期。
	// 推进 miniredis 虚拟时钟触发 TTL 淘汰，模拟固定窗口重置。
	server.FastForward(61 * time.Second)
	// 新窗口首个请求应重新返回 200；若仍 429 说明旧计数未按 TTL 过期。
	if got := call(alice).Code; got != http.StatusOK {
		t.Fatalf("quota not restored after window: %d", got)
	}
}

// TestRateLimitConcurrentRequests 验证多个路由实例并发以同一用户身份请求时，
// 所有响应仅为 200 或 429，Redis 原子计数严格只放行 limit 个请求进入下游。
func TestRateLimitConcurrentRequests(t *testing.T) {
	server := miniredis.RunT(t)
	rdb := testRedisClient(t, server)
	// 两个路由共享同一 Redis、额度 6 与 user-a，24 个并发请求用于放大竞态窗口。
	const limit = 6
	var forwarded atomic.Int32
	// 两个独立 engine 挂载相同身份与额度，模拟多实例共同处理同一用户的并发流量。
	engines := []*gin.Engine{
		newIdentityEngine(t, rdb, limit, service.Identity{UserID: "user-a"}, &forwarded),
		newIdentityEngine(t, rdb, limit, service.Identity{UserID: "user-a"}, &forwarded),
	}
	// 用 WaitGroup 等待 24 个 goroutine 全部完成，再断言总放行数避免读取竞态。
	var group sync.WaitGroup
	for i := range 24 {
		group.Go(func() {
			// 每个请求独立创建响应记录器并交替调用两个 engine，避免并发共享 recorder。
			rec := httptest.NewRecorder()
			engines[i%2].ServeHTTP(rec, testRequest())
			// 并发结果只允许 200 放行或 429 限流；其他状态说明 Lua 或中间件异常。
			if rec.Code != http.StatusOK && rec.Code != http.StatusTooManyRequests {
				t.Errorf("unexpected response: %d %s", rec.Code, rec.Body.String())
			}
		})
	}
	// 所有请求完成前不得读取 forwarded，确保计数稳定。
	group.Wait()
	// 恰好 6 次进入下游：小于 6 表示误拒，大于 6 表示并发下超发放行。
	if forwarded.Load() != limit {
		t.Fatalf("forwarded %d requests, want %d", forwarded.Load(), limit)
	}
}

// TestRateLimitCorruptedCounterFailsClosed 验证计数器键存在有效 TTL 但值非数字时，
// 仓储返回解析错误，中间件 fail-closed 返回 503、不转发请求并记录一条含原因的 Error 日志。
func TestRateLimitCorruptedCounterFailsClosed(t *testing.T) {
	server := miniredis.RunT(t)
	// 预置非数字计数器并赋予正 TTL，使 Lua 走 tonumber 失败分支而不是无 TTL 重置分支。
	const redisKey = "ratelimit:user:user-a"
	if err := server.Set(redisKey, "not-a-number"); err != nil {
		t.Fatal(err)
	}
	// 设置 1 分钟 TTL 很关键：无 TTL 的坏键会被 Lua 当作未初始化窗口直接覆盖放行。
	server.SetTTL(redisKey, time.Minute)

	// 用 observer 日志核心捕获 Error 级别条目，验证失败日志次数与错误字段内容。
	core, logs := observer.New(zap.ErrorLevel)
	engine := gin.New()
	// 记录下游处理器是否被错误放行。
	forwarded := false
	// 路由按生产顺序挂载 OpenAI 错误、固定身份、可观测限流器与下游处理器。
	engine.POST("/test",
		response.UseOpenAIErrors,
		identityAuth(service.Identity{UserID: "user-a"}),
		rateLimitMiddleware(t, testRedisClient(t, server), 5, time.Minute, zap.New(core)),
		func(c *gin.Context) { forwarded = true; c.Status(http.StatusOK) },
	)
	// 用户身份存在且额度正常，唯一故障源是 Redis 中带正 TTL 的非数字计数器。
	rec := httptest.NewRecorder()
	// 发起带 Bearer 头的 POST /test 触发 Lua GET/tonumber 错误。
	engine.ServeHTTP(rec, testRequest())
	// 计数器损坏属于存储异常，必须 503 中止且不转发，不能降级放行或误报 429。
	if forwarded || rec.Code != http.StatusServiceUnavailable {
		t.Fatalf("got forwarded=%v status=%d %s, want 503", forwarded, rec.Code, rec.Body.String())
	}
	// 中间件应恰好记录一条 "rate limit check failed" 错误日志，便于定位限流不可用。
	entries := logs.FilterMessage("rate limit check failed").All()
	if len(entries) != 1 {
		t.Fatalf("expected 1 error log, got %v", entries)
	}
	// 日志 error 字段应保留仓储错误链中的 "rate limit counter is not a number" 原因，避免原因被吞掉。
	errMsg, _ := entries[0].ContextMap()["error"].(string)
	if errMsg == "" || !strings.Contains(errMsg, "rate limit counter is not a number") {
		t.Fatalf("unexpected error log: %q", errMsg)
	}
}

// TestRateLimitCounterWithoutTTLRecovers 验证计数器键缺少 TTL（PTTL < 0）时，
// 即使旧值非数字也会被 Lua 按新窗口重置为 1 并补全 TTL，与带正 TTL 的 fail-closed 行为区分。
func TestRateLimitCounterWithoutTTLRecovers(t *testing.T) {
	server := miniredis.RunT(t)
	const redisKey = "ratelimit:user:user-a"
	if err := server.Set(redisKey, "not-a-number"); err != nil {
		t.Fatal(err)
	}
	// 写入无 TTL 的非数字键，模拟历史残留或 TTL 丢失的计数器；PTTL<0 分支应覆盖旧值。
	var forwarded atomic.Int32
	// 构造单用户路由并追踪放行计数，验证首个请求被当作新窗口处理。
	engine := newIdentityEngine(t, testRedisClient(t, server), 2, service.Identity{UserID: "user-a"}, &forwarded)
	rec := httptest.NewRecorder()
	// 发出的请求带有用户身份，限流器遇到无 TTL 计数器应重置而非报错。
	engine.ServeHTTP(rec, testRequest())
	// 无 TTL 键按未初始化窗口处理返回 200，与带正 TTL 的损坏键 503 形成对照。
	if rec.Code != http.StatusOK {
		t.Fatalf("got %d %s, want 200", rec.Code, rec.Body.String())
	}
	// 回读确认坏值已被覆盖为 1，且新窗口补上了正 TTL；否则后续请求可持续放行或永不过期。
	got, err := server.Get(redisKey)
	if err != nil || got != "1" || server.TTL(redisKey) <= 0 {
		t.Fatalf("expected counter reset to 1 with TTL, got %q ttl=%v err=%v", got, server.TTL(redisKey), err)
	}
}

// TestRateLimitRedisFailure 验证 Redis 命令返回错误时中间件 fail-closed：
// 返回 503 且绝不转发到下游处理器。
func TestRateLimitRedisFailure(t *testing.T) {
	server := miniredis.RunT(t)
	rdb := testRedisClient(t, server)
	// 让 miniredis 对所有 Redis 命令返回错误，精确模拟存储不可用而非仅连接失败。
	server.SetError("ERR redis down")
	var forwarded atomic.Int32
	// 正常身份与额度路由中唯一故障源是 Redis 命令错误，使用原子计数观察是否误转发。
	engine := newIdentityEngine(t, rdb, 5, service.Identity{UserID: "user-a"}, &forwarded)
	rec := httptest.NewRecorder()
	// 发起带身份请求，Lua 执行应返回错误并触发中间件 503 分支。
	engine.ServeHTTP(rec, testRequest())
	// Redis 异常时放行会绕过限流并放大下游压力，因此必须 503 且 forwarded 为 0。
	if rec.Code != http.StatusServiceUnavailable || forwarded.Load() != 0 {
		t.Fatalf("got %d %s forwarded=%d, want 503 and no forwarding", rec.Code, rec.Body.String(), forwarded.Load())
	}
}
