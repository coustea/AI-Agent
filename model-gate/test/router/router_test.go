// router_test.go 验证认证、API Key 管理、网关路由、CORS、日志、恢复及 JSON/SSE 转发。
package router_test

import (
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	"github.com/coustea/ModelGate/internal/config"
	"github.com/coustea/ModelGate/internal/metering"
	"github.com/coustea/ModelGate/internal/model"
	"github.com/coustea/ModelGate/internal/provider"
	"github.com/coustea/ModelGate/internal/proxy"
	"github.com/coustea/ModelGate/internal/repository/mysql"
	redisrepo "github.com/coustea/ModelGate/internal/repository/redis"
	"github.com/coustea/ModelGate/internal/response"
	"github.com/coustea/ModelGate/internal/router"
	"github.com/coustea/ModelGate/internal/service"
	"github.com/gin-gonic/gin"
	"github.com/redis/go-redis/v9"
	"go.uber.org/zap"
	"go.uber.org/zap/zaptest/observer"
	"gorm.io/driver/sqlite"
	"gorm.io/gorm"
	gormlogger "gorm.io/gorm/logger"
)

const (
	userAlice     = "11111111-1111-1111-1111-111111111111"
	userBob       = "22222222-2222-2222-2222-222222222222"
	testJWTSecret = "router-test-jwt-secret-0123456789abcdef"
	// testNVIDIAModel 是 NVIDIA 协议档案中登记的真实模型 ID，测试路由用它覆盖 NVIDIA 代理分支。
	testNVIDIAModel = "nvidia/nemotron-3.5-super-vl-120b-a12b"
)

// testEnv 聚合一次路由测试所需的真实服务栈、内存数据库、miniredis 与 Gin 引擎。
type testEnv struct {
	t            *testing.T
	db           *gorm.DB
	redis        *miniredis.Miniredis
	rdb          *redis.Client
	engine       *gin.Engine
	auth         *service.AuthService
	keys         *service.APIKeyService
	registry     *config.ModelRegistry
	proxies      map[string]http.Handler
	gateway      *service.ModelService
	usage        *metering.UsageRecorder
	usageService *service.UsageService
}

// testModelRoutes 构造路由测试共用的模型规格表：覆盖双 Provider、多模态与不同上下文/输出上限。
func testModelRoutes() map[string]config.ModelSpec {
	route := func(id, providerName string, contextWindow, maxOutput int, vision bool) config.ModelSpec {
		return config.ModelSpec{
			ID:              id,
			Provider:        providerName,
			Vision:          vision,
			ContextWindow:   contextWindow,
			MaxOutputTokens: maxOutput,
		}
	}
	return map[string]config.ModelSpec{
		"test-model":     route("test-model", provider.OpenCodeGo, 100000, 4096, true),
		testNVIDIAModel:  route(testNVIDIAModel, provider.NVIDIA, 100000, 4096, false),
		"small-model":    route("small-model", provider.OpenCodeGo, 1000, 100, false),
		"thinking-model": route("thinking-model", provider.OpenCodeGo, 8192, 2048, false),
	}
}

// newTestEnv 组装使用 SQLite 内存库、miniredis 与可选代理的真实路由栈；limit 为每分钟限流额度，proxies 为按 Provider 索引的上游处理器，log 为测试日志器。
func newTestEnv(t *testing.T, limit int, proxies map[string]http.Handler, log *zap.Logger) *testEnv {
	t.Helper()
	routes := testModelRoutes()
	specs := make([]config.ModelSpec, 0, len(routes))
	for _, spec := range routes {
		specs = append(specs, spec)
	}
	registry := &config.ModelRegistry{Default: "test-model", Models: specs}
	// 复制代理映射：未显式注入代理的用例使用统一的 502 处理器，保证 Chat 路径不触达真实上游。
	proxyMap := make(map[string]http.Handler, len(proxies))
	for name, handler := range proxies {
		proxyMap[name] = handler
	}
	unconfigured := http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		response.OpenAIError(w, http.StatusBadGateway, "upstream handler is not configured", "")
	})
	for _, name := range registry.ProviderNames() {
		if proxyMap[name] == nil {
			proxyMap[name] = unconfigured
		}
	}
	// 用测试名派生独立共享内存库，避免并行用例共享表数据；非法文件名字符替换为下划线。
	dsn := "file:" + strings.NewReplacer("/", "_", " ", "_", "-", "_").Replace(t.Name()) + "?mode=memory&cache=shared"
	db, err := gorm.Open(sqlite.Open(dsn), &gorm.Config{Logger: gormlogger.Default.LogMode(gormlogger.Silent), TranslateError: true})
	if err != nil {
		t.Fatal(err)
	}
	sqlDB, err := db.DB()
	if err != nil {
		t.Fatal(err)
	}
	// SQLite 内存库只保留一条连接，串行化并发写与事务锁，避免锁竞争导致假失败。
	sqlDB.SetMaxOpenConns(1)
	// 用例结束关闭底层连接，释放共享内存库。
	t.Cleanup(func() { _ = sqlDB.Close() })
	// users 在生产由 Mentorly 建表，测试独立创建用户账号。
	if err := db.Exec("CREATE TABLE users (id TEXT PRIMARY KEY, status INTEGER NOT NULL)").Error; err != nil {
		t.Fatal(err)
	}
	// 预置普通 UUID、opaque-user 与含特殊字符的长 ID，覆盖非 UUID 用户标识契约。
	for _, id := range []string{userAlice, userBob, "opaque-user", "tenant:user.name@example.com-" + strings.Repeat("x", 80)} {
		if err := db.Exec("INSERT INTO users (id,status) VALUES (?,1)", id).Error; err != nil {
			t.Fatal(err)
		}
	}
	// 只迁移 ModelGate 自有的 api_keys 与 usage_records，users 表由外部维护。
	if err := mysql.Migrate(db); err != nil {
		t.Fatal(err)
	}
	// 注入真实仓储与服务，启用用户状态查询以覆盖账号停用后的即时失效。
	apiKeyRepository := mysql.NewAPIKeyRepository(db)
	auth := service.NewAuthService(testJWTSecret, mysql.ActiveUser(db))
	usageRepository := mysql.NewUsageRepository(db)
	// 32 字节加密密钥满足默认 Key AES-GCM 密文生成与解密的最小长度。
	keys, err := service.NewAPIKeyService(apiKeyRepository, "0123456789abcdef0123456789abcdef", log)
	if err != nil {
		t.Fatal(err)
	}
	// miniredis 承载限流与模型选择状态，避免测试依赖外部 Redis。
	server := miniredis.RunT(t)
	rdb := redis.NewClient(&redis.Options{Addr: server.Addr()})
	t.Cleanup(func() { _ = rdb.Close() })
	// Usage 记录器写超时 5 秒，使终态与重放快照在客户端取消后仍需完成有界写库。
	usage, err := metering.NewUsageRecorder(usageRepository, 5*time.Second, log)
	if err != nil {
		t.Fatal(err)
	}
	usageService := service.NewUsageService(usageRepository)
	selection, err := redisrepo.NewModelSelectionRepository(rdb)
	if err != nil {
		t.Fatal(err)
	}
	// 网关装配默认模型 test-model 与 5% 上下文安全余量。
	gateway, err := service.NewModelService(registry, proxyMap, usage, selection, 0.05, log)
	if err != nil {
		t.Fatal(err)
	}
	// 限流仓储按调用方传入的每分钟 limit 计数。
	rateLimitStore, err := redisrepo.NewRateLimitRepository(rdb, limit, time.Minute)
	if err != nil {
		t.Fatal(err)
	}
	// router.New 挂载与生产一致的全部中间件和路由，测试直接通过该引擎发送请求。
	engine := router.New(auth, keys, usageService, gateway, rateLimitStore, log)
	return &testEnv{t: t, db: db, redis: server, rdb: rdb, engine: engine, auth: auth, keys: keys, registry: registry, proxies: proxyMap, gateway: gateway, usage: usage, usageService: usageService}
}

// signRouterJWT 生成供管理接口测试使用的 HS256 用户 JWT。
func signRouterJWT(t *testing.T, userID string) string {
	t.Helper()
	// 手写紧凑 JWS：头与载荷用无填充 base64url 编码，避免测试依赖内部签发实现。
	encode := func(value map[string]any) string {
		raw, err := json.Marshal(value)
		if err != nil {
			t.Fatal(err)
		}
		return base64.RawURLEncoding.EncodeToString(raw)
	}
	// exp 设为未来一小时满足必需过期时间校验；sub 为传入用户 ID。
	signingInput := encode(map[string]any{"alg": "HS256", "typ": "JWT"}) + "." +
		encode(map[string]any{"sub": userID, "exp": time.Now().Add(time.Hour).Unix()})
	// 使用与 AuthService 相同的测试密钥做 HMAC-SHA256，签名输入为 header.payload。
	mac := hmac.New(sha256.New, []byte(testJWTSecret))
	_, _ = mac.Write([]byte(signingInput))
	return signingInput + "." + base64.RawURLEncoding.EncodeToString(mac.Sum(nil))
}

// jwtAuth 为指定用户构造 Authorization 请求头值，供直接调用管理接口的用例使用。
func (e *testEnv) jwtAuth(userID string) string {
	return "Bearer " + signRouterJWT(e.t, userID)
}

// managementPath 返回 JWT 管理的 API Key 集合路径，统一测试入口避免各用例硬编码。
func (e *testEnv) managementPath() string {
	return "/api-keys"
}

// createKey 直接通过服务创建普通 API Key，返回仅本次可见的明文与记录 ID；expiresIn 为 0 表示永久有效。
func (e *testEnv) createKey(userID, name string, expiresIn int64) (string, int64) {
	e.t.Helper()
	// 直接调用服务绕过 HTTP 层，专用于准备鉴权或转发测试所需凭据；服务错误即终止测试。
	plain, record, err := e.keys.Create(e.t.Context(), userID, name, expiresIn)
	if err != nil {
		e.t.Fatal(err)
	}
	return plain, record.ID
}

// ensureDefault 调用 JWT 管理接口获取默认 Key，并校验响应不缓存且返回标准 mg_ 明文。
func (e *testEnv) ensureDefault(authorization string) string {
	e.t.Helper()
	// 通过 JWT 接口获取默认 Key，避免直接读取服务内部状态。
	rec := e.request("POST", "/api-keys/default", authorization, "", nil)
	// 明文凭据响应必须禁止缓存，否则代理或浏览器可能留存 Key。
	if rec.Code != http.StatusOK || rec.Header().Get("Cache-Control") != "no-store" {
		e.t.Fatalf("default key: %d %v %s", rec.Code, rec.Header(), rec.Body.String())
	}
	// 对外响应不得出现持久化摘要或密文字段，仅暴露一次性明文。
	if strings.Contains(rec.Body.String(), "key_hash") || strings.Contains(rec.Body.String(), "encrypted_api_key") {
		e.t.Fatal("default key response must not expose stored credential columns")
	}
	body := decodeEnvelope(e.t, rec)
	var payload apiKeyDTO
	if err := json.Unmarshal(body.Data, &payload); err != nil {
		e.t.Fatal(err)
	}
	// 格式固定为 mg_ 加 32 字节 base64url，总长 46，也为后续哈希校验提供真实输入。
	if !strings.HasPrefix(payload.APIKey, "mg_") || len(payload.APIKey) != 46 {
		e.t.Fatalf("unexpected default key: %q", payload.APIKey)
	}
	return payload.APIKey
}

// request 通过 env.engine 执行一次 HTTP 请求，并为未显式指定思考模式的聊天请求补齐规范 off 夹具。
// 缺失模式的生产行为由单独用例直接调用 serve 验证，避免默认填充掩盖严格契约。
func (e *testEnv) request(method, path, authorization, body string, headers map[string]string) *httptest.ResponseRecorder {
	e.t.Helper()
	if method == http.MethodPost && strings.HasSuffix(path, "/v1/chat/completions") && body != "" {
		var payload map[string]json.RawMessage
		if err := json.Unmarshal([]byte(body), &payload); err == nil {
			if _, exists := payload["reasoning"]; !exists {
				payload["reasoning"] = json.RawMessage(`"off"`)
				if encoded, err := json.Marshal(payload); err == nil {
					body = string(encoded)
				}
			}
		}
	}
	return e.serve(method, path, authorization, body, headers)
}

// serve 按原样发送 HTTP 请求并返回记录器，供需要验证缺失字段的严格协议用例使用。
func (e *testEnv) serve(method, path, authorization, body string, headers map[string]string) *httptest.ResponseRecorder {
	e.t.Helper()
	var reader io.Reader
	// 仅在有请求体时构造 reader 并设置 JSON Content-Type，避免 GET 请求带多余头。
	if body != "" {
		reader = strings.NewReader(body)
	}
	// 复用测试 Context，使请求取消信号与超时随测试生命周期传递。
	req := httptest.NewRequestWithContext(e.t.Context(), method, path, reader)
	if authorization != "" {
		req.Header.Set("Authorization", authorization)
	}
	if body != "" {
		req.Header.Set("Content-Type", "application/json")
	}
	// 自定义请求头最后写入，允许用例覆盖默认头或注入跨域、调用关联等测试头。
	for name, value := range headers {
		req.Header.Set(name, value)
	}
	rec := httptest.NewRecorder()
	// 直接调用 Gin 引擎而不启动网络服务，同步获得完整响应。
	e.engine.ServeHTTP(rec, req)
	return rec
}

// envelope 是普通 JSON 接口统一信封的解码目标，Data 保留原始 JSON 以便按用例选择结构。
type envelope struct {
	Code    int             `json:"code"`
	Message string          `json:"message"`
	Data    json.RawMessage `json:"data"`
}

// errorEnvelope 是 OpenAI 兼容错误体的解码目标，用于非信封错误协议的断言。
type errorEnvelope struct {
	Error struct {
		Message string `json:"message"`
		Type    string `json:"type"`
		Code    string `json:"code"`
	} `json:"error"`
}

// apiKeyDTO 汇总管理接口测试关心的 Key 元数据与可选一次性明文。
type apiKeyDTO struct {
	ID        int64      `json:"id"`
	Name      string     `json:"name"`
	KeyPrefix string     `json:"key_prefix"`
	Status    int16      `json:"status"`
	ExpiresAt *time.Time `json:"expires_at"`
	CreatedAt time.Time  `json:"created_at"`
	APIKey    string     `json:"api_key"`
}

// decodeEnvelope 解码统一成功/失败信封，并仅以 message 非空作为网关信封识别条件；缺少 code/data 字段的 JSON 仍会通过。
func decodeEnvelope(t *testing.T, rec *httptest.ResponseRecorder) envelope {
	t.Helper()
	var body envelope
	if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil {
		t.Fatalf("decode envelope response %q: %v", rec.Body.String(), err)
	}
	// 统一信封必须带 message，空值说明响应不是网关信封协议。
	if body.Message == "" {
		t.Fatalf("response is not a unified envelope: %q", rec.Body.String())
	}
	return body
}

// decodeError 解码 OpenAI 风格错误体，并断言 error.message 与 error.type 非空。
func decodeError(t *testing.T, rec *httptest.ResponseRecorder) errorEnvelope {
	t.Helper()
	var body errorEnvelope
	if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil {
		t.Fatalf("decode error response %q: %v", rec.Body.String(), err)
	}
	// 两个字段都由协议层固定填充，缺失说明误用了普通信封或写错了错误结构。
	if body.Error.Message == "" || body.Error.Type == "" {
		t.Fatalf("response is not a unified error body: %q", rec.Body.String())
	}
	return body
}

// TestRoutesAndRemovedOldRoutes 验证健康检查响应形状，以及已移除的公开、管理及旧 v1 路由不再注册并统一返回 404。
func TestRoutesAndRemovedOldRoutes(t *testing.T) {
	// 无上游代理即可验证路由表与全局中间件行为。
	env := newTestEnv(t, 60, nil, zap.NewNop())

	// 健康检查是未认证公开端点，响应体精确匹配统一成功信封。
	rec := env.request("GET", "/health", "", "", nil)
	if rec.Code != http.StatusOK || rec.Body.String() != `{"code":0,"message":"ok","data":{"status":"ok"}}` {
		t.Fatalf("unexpected health response: %d %s", rec.Code, rec.Body.String())
	}
	// 已移除的公开、管理及 v1 Key 路由与未知路径都应返回 404；携带无效 Bearer 也不会进入认证路由组。
	for _, tc := range []struct{ method, path string }{
		{"GET", "/public/api-key"},
		{"POST", "/admin/api-keys"},
		{"GET", "/v1/api-keys"},
		{"GET", "/missing"},
	} {
		rec := env.request(tc.method, tc.path, "Bearer invalid", "", nil)
		// /missing 去掉认证头再验一次，确认未知路径本身始终是 404 路由错误。
		if tc.path == "/missing" {
			rec = env.request(tc.method, tc.path, "", "", nil)
		}
		// 所有未匹配路径都使用统一错误信封并包含 route not found 文案。
		if rec.Code != http.StatusNotFound || !strings.Contains(rec.Body.String(), `"route not found"`) {
			t.Fatalf("%s %s: got %d %s, want 404", tc.method, tc.path, rec.Code, rec.Body.String())
		}
	}
}

// TestManagementJWTAuth 覆盖管理接口的 Bearer/JWT 错误映射、成功信封形状，以及 JWT 与 API Key 在管理、Usage 查询和模型接口上的认证边界。
func TestManagementJWTAuth(t *testing.T) {
	env := newTestEnv(t, 60, nil, zap.NewNop())
	// 使用空 Key 列表的 /api-keys 入口验证认证层，不依赖具体业务数据。
	path := env.managementPath()
	validAuth := env.jwtAuth(userAlice)

	// 表驱动覆盖缺失、格式错误、未知令牌与合法令牌，并固定每种 401 的对外消息。
	cases := []struct {
		name, authorization string
		status              int
		message             string
	}{
		{"missing header", "", 401, "Missing Authorization header"},
		{"wrong scheme", "Basic abc", 401, "Invalid Authorization header format"},
		{"missing token", "Bearer", 401, "Invalid Authorization header format"},
		{"extra token", "Bearer a b", 401, "Invalid Authorization header format"},
		{"unknown token", "Bearer not-a-jwt", 401, "Invalid or expired token"},
		{"valid", validAuth, 200, ""},
		{"case insensitive scheme", "  bEaReR  " + signRouterJWT(t, userAlice) + "  ", 200, ""},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			rec := env.request("GET", path, tc.authorization, "", nil)
			if rec.Code != tc.status {
				t.Fatalf("got %d %s, want %d", rec.Code, rec.Body.String(), tc.status)
			}
			// 认证失败响应必须同时满足 HTTP 状态与信封 code/message，便于客户端按信封解析。
			if tc.status >= http.StatusBadRequest {
				if body := decodeEnvelope(t, rec); body.Code != tc.status || body.Message != tc.message {
					t.Fatalf("got code=%d message=%q, want %d %q", body.Code, body.Message, tc.status, tc.message)
				}
				return
			}
			// 合法 JWT 的管理列表返回 code=0、message=ok，空数据为 JSON 数组 []。
			if body := decodeEnvelope(t, rec); body.Code != 0 || body.Message != "ok" || string(body.Data) != "[]" {
				t.Fatalf("management success must return envelope array, got %s", rec.Body.String())
			}
		})
	}

	// JWT 可用于管理接口与 Usage 查询；推理与模型目录只接受 API Key。
	for _, tc := range []struct {
		method, path, body string
		envelope           bool
	}{
		{"GET", "/v1/models", "", true},
		{"POST", "/v1/chat/completions", `{"model":"test-model","reasoning":"off","messages":[]}`, false},
	} {
		rec := env.request(tc.method, tc.path, validAuth, tc.body, nil)
		if rec.Code != http.StatusUnauthorized {
			t.Fatalf("JWT accepted on %s %s: %d %s", tc.method, tc.path, rec.Code, rec.Body.String())
		}
		// /v1/models 返回普通 JSON 信封，/v1/chat/completions 返回 OpenAI 错误体，不能用 JWT 替代 API Key。
		if tc.envelope {
			if body := decodeEnvelope(t, rec); body.Code != http.StatusUnauthorized {
				t.Fatalf("model route must return envelope error: %s", rec.Body.String())
			}
		} else {
			decodeError(t, rec)
		}
	}

	// 用户 API Key 不能访问 JWT 管理接口，也不能访问 Usage 查询。
	apiKey, _ := env.createKey(userAlice, "not-a-jwt", 0)
	// 普通 API Key 经 Bearer 提取后交由 JWT 校验，因 token 格式非法在验签前被拒绝，并返回固定 401 文案。
	if rec := env.request("GET", path, "Bearer "+apiKey, "", nil); rec.Code != http.StatusUnauthorized ||
		!strings.Contains(rec.Body.String(), "Invalid or expired token") {
		t.Fatalf("API key accepted by management API: %d %s", rec.Code, rec.Body.String())
	}
	for _, tc := range []struct{ method, path, body string }{
		{"POST", "/v1/usage/query", `{"run_ids":["run-1"]}`},
		{"GET", "/v1/usage/runs/run-1", ""},
	} {
		// Usage 查询接口接受合法 JWT；同一请求改用 API Key 后返回 401 信封错误。
		rec := env.request(tc.method, tc.path, validAuth, tc.body, nil)
		if rec.Code != http.StatusOK {
			t.Fatalf("JWT rejected on %s %s: %d %s", tc.method, tc.path, rec.Code, rec.Body.String())
		}
		rec = env.request(tc.method, tc.path, "Bearer "+apiKey, tc.body, nil)
		if rec.Code != http.StatusUnauthorized {
			t.Fatalf("API key accepted on %s %s: %d %s", tc.method, tc.path, rec.Code, rec.Body.String())
		}
		if body := decodeEnvelope(t, rec); body.Code != http.StatusUnauthorized {
			t.Fatalf("usage route must return envelope error: %s", rec.Body.String())
		}
	}

	// 带合法 JWT 访问已删除的项目级路径仍返回 404，防止旧客户端误以为路由存在。
	if rec := env.request("GET", "/api/v1/projects/test-project/users/u/api-keys", validAuth, "", nil); rec.Code != http.StatusNotFound {
		t.Fatalf("legacy project route still exists: %d %s", rec.Code, rec.Body.String())
	}
}

// TestUserKeyLifecycle 覆盖默认 Key 重复申请复用与单条持久化、重命名权限及重命名不使凭据失效，以及账号停用或删除后的即时失效。
func TestUserKeyLifecycle(t *testing.T) {
	env := newTestEnv(t, 60, nil, zap.NewNop())
	auth := env.jwtAuth(userAlice)
	// 默认 Key 首次获取即创建并持久化，第二次调用必须复用同一明文。
	defaultKey := env.ensureDefault(auth)
	if again := env.ensureDefault(auth); again != defaultKey {
		t.Fatal("valid default key must be reused")
	}
	var rows []model.APIKey
	// 数据库中只允许存在一条默认 Key 记录，且必须保存可解密密文而非明文。
	if err := env.db.Find(&rows).Error; err != nil || len(rows) != 1 || rows[0].EncryptedAPIKey == nil {
		t.Fatalf("default key was not persisted once: count=%d err=%v", len(rows), err)
	}
	// 持久化摘要是明文 UTF-8 的 SHA-256 十六进制摘要，用于后续校验与查找。
	digest := sha256.Sum256([]byte(defaultKey))
	if rows[0].KeyHash != hex.EncodeToString(digest[:]) {
		t.Fatal("stored default key hash does not match returned plaintext")
	}
	// 创建普通 Key 后覆盖重命名路径：非本人 404、本人成功、重复提交幂等成功。
	plain, id := env.createKey(userAlice, "old", 0)
	path := "/api-keys/" + strconv.FormatInt(id, 10) + "/name"
	for _, tc := range []struct {
		jwt, body string
		status    int
	}{
		{env.jwtAuth(userBob), `{"name":"other"}`, 404},
		{auth, `{"name":"new"}`, 200},
		{auth, `{"name":"new"}`, 200},
	} {
		if rec := env.request("PATCH", path, tc.jwt, tc.body, nil); rec.Code != tc.status {
			t.Fatalf("rename: %d %s", rec.Code, rec.Body.String())
		}
	}
	var renamed model.APIKey
	if err := env.db.First(&renamed, id).Error; err != nil || renamed.Name != "new" {
		t.Fatal("rename not persisted", err)
	}
	// 重命名不应撤销或轮换凭据，原明文的目录访问保持有效。
	if rec := env.request("GET", "/v1/models", "Bearer "+plain, "", nil); rec.Code != 200 {
		t.Fatal("rename invalidated key")
	}
	// 用户停用与删除是账号失效的两种来源：先 UPDATE status=0，再 DELETE 用户行。
	for _, sql := range []string{"UPDATE users SET status=0 WHERE id=?", "DELETE FROM users WHERE id=?"} {
		if err := env.db.Exec(sql, userAlice).Error; err != nil {
			t.Fatal(err)
		}
		// 五条路径覆盖 JWT 管理、默认 Key、API Key 模型目录/切换与 Usage 查询，全部必须立即 401。
		for _, tc := range []struct{ method, path, body, bearer string }{
			{"GET", "/api-keys", "", auth},
			{"POST", "/api-keys/default", "", auth},
			{"GET", "/v1/models", "", "Bearer " + plain},
			{"POST", "/v1/models/select", `{"model":"test-model"}`, "Bearer " + plain},
			{"POST", "/v1/usage/query", `{"run_ids":["run-1"]}`, auth},
		} {
			if rec := env.request(tc.method, tc.path, tc.bearer, tc.body, nil); rec.Code != 401 {
				t.Fatalf("inactive owner accepted by %s: %d", tc.path, rec.Code)
			}
		}
	}
}

// TestDefaultKeyReissuedAfterRevocation 确认撤销默认 Key 后再次申请会创建新的有效默认 Key。
func TestDefaultKeyReissuedAfterRevocation(t *testing.T) {
	env := newTestEnv(t, 60, nil, zap.NewNop())
	auth := env.jwtAuth(userAlice)
	// 先确认有效默认 Key 会被复用，再通过管理接口撤销它。
	firstKey := env.ensureDefault(auth)
	if again := env.ensureDefault(auth); again != firstKey {
		t.Fatal("valid default key must be reused")
	}
	var first model.APIKey
	// 定位当前用户唯一的有效且带密文的默认 Key 记录，作为撤销目标。
	if err := env.db.Where("user_id = ? AND status = ? AND encrypted_api_key IS NOT NULL",
		userAlice, model.APIKeyStatusActive).First(&first).Error; err != nil {
		t.Fatal(err)
	}
	// DELETE /api-keys/:id 将状态改为 revoked，并应立即让明文失效。
	if rec := env.request("DELETE", "/api-keys/"+strconv.FormatInt(first.ID, 10), auth, "", nil); rec.Code != http.StatusOK {
		t.Fatalf("revoke default: %d %s", rec.Code, rec.Body.String())
	}
	// 被撤销的默认 Key 明文后续模型请求返回 401，证明查找按 active 状态过滤。
	if rec := env.request("GET", "/v1/models", "Bearer "+firstKey, "", nil); rec.Code != http.StatusUnauthorized {
		t.Fatalf("revoked default key still accepted: %d %s", rec.Code, rec.Body.String())
	}
	// 再次获取默认 Key 应新建一条记录，不能复活已撤销记录或返回同一明文。
	secondKey := env.ensureDefault(auth)
	if secondKey == firstKey {
		t.Fatal("revoked default key must not be reissued")
	}
	var rows []model.APIKey
	// 保留两条带密文记录（旧 revoked、新 active）用于审计与默认 Key 幂等语义。
	if err := env.db.Where("user_id = ? AND encrypted_api_key IS NOT NULL", userAlice).
		Order("id").Find(&rows).Error; err != nil || len(rows) != 2 {
		t.Fatalf("expected revoked and recreated default rows: count=%d err=%v", len(rows), err)
	}
	// 按 id 排序后旧记录必须 revoked，新记录 active 且摘要不同，说明是真正重新签发。
	if rows[0].ID != first.ID || rows[0].Status != model.APIKeyStatusRevoked ||
		rows[1].Status != model.APIKeyStatusActive || rows[1].KeyHash == first.KeyHash {
		t.Fatalf("unexpected default key lifecycle: %+v", rows)
	}
	// 新默认 Key 的摘要同样匹配返回明文，确保持久化凭据可直接校验。
	secondDigest := sha256.Sum256([]byte(secondKey))
	if rows[1].KeyHash != hex.EncodeToString(secondDigest[:]) {
		t.Fatal("reissued default key hash does not match returned plaintext")
	}
}

// TestDefaultKeyConcurrentRequestsReturnSameKey 确认同一用户并发申请只落一条有效默认 Key。
func TestDefaultKeyConcurrentRequestsReturnSameKey(t *testing.T) {
	env := newTestEnv(t, 60, nil, zap.NewNop())
	auth := env.jwtAuth(userAlice)
	// 8 个并发请求模拟同一用户同时首次申请默认 Key。
	const workers = 8
	ctx := t.Context()
	// 每个 worker 写入独立索引的记录器，避免共享 slice 元素产生数据竞争。
	recorders := make([]*httptest.ResponseRecorder, workers)
	var wg sync.WaitGroup
	for i := range workers {
		wg.Add(1)
		go func(index int) {
			defer wg.Done()
			// 每个请求独立构造 Request 与 Recorder，保证并发执行时互不共享可变状态。
			req := httptest.NewRequestWithContext(ctx, "POST", "/api-keys/default", nil)
			req.Header.Set("Authorization", auth)
			rec := httptest.NewRecorder()
			env.engine.ServeHTTP(rec, req)
			recorders[index] = rec
		}(i)
	}
	// 等待全部请求完成后再读取 recorders，避免与 handler 并发访问响应。
	wg.Wait()
	var key string
	// 每个并发响应都必须成功并返回完全相同的明文字符串，说明复用而非重复签发。
	for _, rec := range recorders {
		if rec.Code != http.StatusOK {
			t.Fatalf("concurrent default key: %d %s", rec.Code, rec.Body.String())
		}
		var payload apiKeyDTO
		if err := json.Unmarshal(decodeEnvelope(t, rec).Data, &payload); err != nil {
			t.Fatal(err)
		}
		if key == "" {
			key = payload.APIKey
		} else if payload.APIKey != key {
			t.Fatalf("concurrent default keys differ: %q != %q", payload.APIKey, key)
		}
	}
	var count int64
	// 数据库最终只保留一条 active 且带密文的默认 Key，验证并发申请最终收敛为单条；SQLite 单连接串行化事务且表上无每用户唯一约束，不证明生产 MySQL FOR UPDATE 行锁。
	if err := env.db.Model(&model.APIKey{}).
		Where("user_id = ? AND status = ? AND encrypted_api_key IS NOT NULL", userAlice, model.APIKeyStatusActive).
		Count(&count).Error; err != nil || count != 1 {
		t.Fatalf("expected one active default key, count=%d err=%v", count, err)
	}
}

// TestDefaultKeysIndependentPerUser 确认不同用户各自获得独立默认 Key，且不能读取或撤销对方记录。
func TestDefaultKeysIndependentPerUser(t *testing.T) {
	env := newTestEnv(t, 60, nil, zap.NewNop())
	aliceAuth := env.jwtAuth(userAlice)
	bobAuth := env.jwtAuth(userBob)
	// 两用户各自申请默认 Key，首次结果必须不同且重复获取保持稳定。
	aliceKey := env.ensureDefault(aliceAuth)
	bobKey := env.ensureDefault(bobAuth)
	if aliceKey == bobKey {
		t.Fatal("different users must receive independent default keys")
	}
	if again := env.ensureDefault(aliceAuth); again != aliceKey {
		t.Fatal("alice default key must remain stable")
	}
	if again := env.ensureDefault(bobAuth); again != bobKey {
		t.Fatal("bob default key must remain stable")
	}
	var bobRow model.APIKey
	// 读取 Bob 的默认 Key 记录 ID，作为 Alice 越权访问目标。
	if err := env.db.Where("user_id = ? AND encrypted_api_key IS NOT NULL", userBob).First(&bobRow).Error; err != nil {
		t.Fatal(err)
	}
	bobPath := "/api-keys/" + strconv.FormatInt(bobRow.ID, 10)
	// 跨用户读取与删除统一返回 404 而非 403，避免向调用方确认他人 Key 存在。
	if rec := env.request("GET", bobPath, aliceAuth, "", nil); rec.Code != http.StatusNotFound {
		t.Fatalf("alice read bob key: %d %s", rec.Code, rec.Body.String())
	}
	if rec := env.request("DELETE", bobPath, aliceAuth, "", nil); rec.Code != http.StatusNotFound {
		t.Fatalf("alice revoke bob key: %d %s", rec.Code, rec.Body.String())
	}
	// 两个用户的 Key 各自可独立通过模型目录鉴权，互不影响。
	if rec := env.request("GET", "/v1/models", "Bearer "+aliceKey, "", nil); rec.Code != http.StatusOK {
		t.Fatalf("alice key rejected: %d %s", rec.Code, rec.Body.String())
	}
	if rec := env.request("GET", "/v1/models", "Bearer "+bobKey, "", nil); rec.Code != http.StatusOK {
		t.Fatalf("bob key rejected: %d %s", rec.Code, rec.Body.String())
	}
	// Alice 的列表只包含自己的 Key，响应中不得出现 Bob 的 key_prefix。
	listed := env.request("GET", "/api-keys", aliceAuth, "", nil)
	if listed.Code != http.StatusOK || strings.Contains(listed.Body.String(), bobRow.KeyPrefix) {
		t.Fatalf("alice list leaked bob key: %d %s", listed.Code, listed.Body.String())
	}
}

// TestDefaultKeyCorruptRowIsReissued 确认当前用户唯一默认记录损坏时撤销并重新签发。
func TestDefaultKeyCorruptRowIsReissued(t *testing.T) {
	env := newTestEnv(t, 60, nil, zap.NewNop())
	auth := env.jwtAuth(userAlice)
	firstKey := env.ensureDefault(auth)
	// 将密文改成无法按 v1 格式解密的值，模拟存储损坏或密钥轮换后的失效默认记录。
	if err := env.db.Model(&model.APIKey{}).Where("user_id = ?", userAlice).
		Update("encrypted_api_key", "v1:corrupted").Error; err != nil {
		t.Fatal(err)
	}
	// 下次申请必须识别解密失败并重新签发，而不是返回损坏记录。
	secondKey := env.ensureDefault(auth)
	if secondKey == firstKey {
		t.Fatal("corrupted default key must be reissued")
	}
	var rows []model.APIKey
	// 损坏记录被撤销并新增 active 记录，两条记录按 id 升序保留审计轨迹。
	if err := env.db.Where("user_id = ?", userAlice).Order("id").Find(&rows).Error; err != nil || len(rows) != 2 {
		t.Fatalf("expected revoked and recreated default rows: count=%d err=%v", len(rows), err)
	}
	// 旧记录状态为 revoked，新记录为 active，防止继续复用不可解密的默认 Key。
	if rows[0].Status != model.APIKeyStatusRevoked || rows[1].Status != model.APIKeyStatusActive {
		t.Fatalf("unexpected corrupted default key lifecycle: %+v", rows)
	}
}

// TestAPIKeyManagement 覆盖普通 API Key 的创建校验与响应脱敏、有效期与用户隔离、列表/详情/删除语义及幂等撤销。
func TestAPIKeyManagement(t *testing.T) {
	env := newTestEnv(t, 60, nil, zap.NewNop())
	path := env.managementPath()
	aliceAuth := env.jwtAuth(userAlice)
	bobAuth := env.jwtAuth(userBob)

	// 创建永久 Key，记录只绑定 JWT 中的用户。
	rec := env.request("POST", path, aliceAuth, `{"name":" 开发环境 ","expires_in":0}`, nil)
	// 创建响应必须先禁止缓存，且只返回一次明文，不得泄露 key_hash 或加密密文列。
	if rec.Code != http.StatusCreated || rec.Header().Get("Cache-Control") != "no-store" {
		t.Fatalf("create failed: %d %v %s", rec.Code, rec.Header(), rec.Body.String())
	}
	if strings.Contains(rec.Body.String(), "key_hash") || strings.Contains(rec.Body.String(), "encrypted_api_key") {
		t.Fatal("response must not expose key_hash or encrypted_api_key")
	}
	var created apiKeyDTO
	if err := json.Unmarshal(decodeEnvelope(t, rec).Data, &created); err != nil {
		t.Fatal(err)
	}
	// expires_in=0 表示永久有效（expires_at 为 nil），名称首尾空白已规范化。
	if created.ID == 0 || created.Name != "开发环境" || created.Status != model.APIKeyStatusActive ||
		created.ExpiresAt != nil || created.CreatedAt.IsZero() {
		t.Fatalf("unexpected created metadata: %+v", created)
	}
	// 明文为 mg_ 前缀加 43 字符 base64url 随机串（总长 46），key_prefix 为其前 11 字符。
	if !strings.HasPrefix(created.APIKey, "mg_") || len(created.APIKey) != 46 || created.KeyPrefix != created.APIKey[:11] {
		t.Fatalf("unexpected key material: %+v", created)
	}
	// 完整明文不落库，数据库仅保存 SHA-256 摘要与 key_prefix 等元数据，并绑定 JWT sub 对应用户。
	digest := sha256.Sum256([]byte(created.APIKey))
	var stored model.APIKey
	if err := env.db.First(&stored, created.ID).Error; err != nil {
		t.Fatal(err)
	}
	if stored.KeyHash != hex.EncodeToString(digest[:]) || stored.UserID != userAlice {
		t.Fatalf("unexpected stored key: %+v", stored)
	}
	// 表驱动覆盖 JSON 形状错误与业务字段错误，两者均返回 400 统一错误信封并保留稳定消息。
	invalidCases := []struct {
		name, body, message string
	}{
		{"malformed json", `{bad`, "invalid request body"},
		{"missing expires_in", `{"name":"x"}`, "expires_in is required"},
		{"wrong type expires_in", `{"name":"x","expires_in":"60"}`, "invalid request body"},
		{"blank name", `{"name":"   ","expires_in":0}`, "api key name must be 1-100 characters"},
		{"negative expires_in", `{"name":"x","expires_in":-1}`, "expires_in must be 0 or a positive duration within range"},
	}
	for _, tc := range invalidCases {
		t.Run(tc.name, func(t *testing.T) {
			rec := env.request("POST", path, aliceAuth, tc.body, nil)
			// 子测试逐个断言状态码和信封 message，避免只检查状态而漏掉错误文案回归。
			if rec.Code != http.StatusBadRequest {
				t.Fatalf("got %d %s, want 400", rec.Code, rec.Body.String())
			}
			if body := decodeEnvelope(t, rec); body.Code != http.StatusBadRequest || body.Message != tc.message {
				t.Fatalf("got %d %s, want message %q", rec.Code, rec.Body.String(), tc.message)
			}
		})
	}

	// JWT 关联的用户不存在时，先由鉴权中间件拒绝。
	// 192 字符的 sub 是合法 JWT 但 users 表无对应启用账号，认证中间件必须在进入处理器前返回 401。
	rec = env.request("POST", path, "Bearer "+signRouterJWT(t, strings.Repeat("u", 192)), `{"name":"x","expires_in":0}`, nil)
	if rec.Code != http.StatusUnauthorized {
		t.Fatalf("too-long user_id: got %d %s", rec.Code, rec.Body.String())
	}
	// 已登记的非 UUID 用户 ID（含冒号、点、@ 与长前缀）应可正常创建并列出 Key，不做 UUID 格式假设。
	opaqueUser := "tenant:user.name@example.com-" + strings.Repeat("x", 80)
	opaqueAuth := env.jwtAuth(opaqueUser)
	// 创建与列表均返回成功，证明用户标识作为不透明字符串原样传递。
	if rec := env.request("POST", path, opaqueAuth, `{"name":"opaque","expires_in":0}`, nil); rec.Code != http.StatusCreated {
		t.Fatalf("opaque user_id rejected: %d %s", rec.Code, rec.Body.String())
	}
	if rec := env.request("GET", path, opaqueAuth, "", nil); rec.Code != http.StatusOK {
		t.Fatalf("opaque user_id list failed: %d %s", rec.Code, rec.Body.String())
	}

	// 正数有效期。
	// 记录请求前时间戳，用于给 expires_at 留出 ±1 秒容差以吸收时钟与处理耗时。
	before := time.Now().UTC()
	rec = env.request("POST", path, aliceAuth, `{"name":"one hour","expires_in":3600}`, nil)
	if rec.Code != http.StatusCreated {
		t.Fatalf("create with expiration failed: %d %s", rec.Code, rec.Body.String())
	}
	var timed apiKeyDTO
	if err := json.Unmarshal(decodeEnvelope(t, rec).Data, &timed); err != nil {
		t.Fatal(err)
	}
	// expires_at 必须落在请求开始后一小时附近，允许一秒边界容差。
	if timed.ExpiresAt == nil || timed.ExpiresAt.Before(before.Add(time.Hour-time.Second)) || timed.ExpiresAt.After(time.Now().UTC().Add(time.Hour+time.Second)) {
		t.Fatalf("unexpected expires_at: %v", timed.ExpiresAt)
	}

	// Bob 创建自己的 Key，用于验证列表与详情严格按 JWT 用户隔离。
	bobRec := env.request("POST", path, bobAuth, `{"name":"bob-key","expires_in":0}`, nil)
	if bobRec.Code != http.StatusCreated {
		t.Fatalf("bob create failed: %d %s", bobRec.Code, bobRec.Body.String())
	}
	var bobKey apiKeyDTO
	if err := json.Unmarshal(decodeEnvelope(t, bobRec).Data, &bobKey); err != nil {
		t.Fatal(err)
	}

	listRec := env.request("GET", path, aliceAuth, "", nil)
	// Alice 列表不得包含明文、摘要或密文列，且只返回两条自己的 Key（按 id 倒序最新在前）。
	if listRec.Code != http.StatusOK || strings.Contains(listRec.Body.String(), `"api_key"`) ||
		strings.Contains(listRec.Body.String(), "key_hash") || strings.Contains(listRec.Body.String(), "encrypted_api_key") {
		t.Fatalf("unexpected list response: %d %s", listRec.Code, listRec.Body.String())
	}
	var aliceKeys []apiKeyDTO
	if err := json.Unmarshal(decodeEnvelope(t, listRec).Data, &aliceKeys); err != nil {
		t.Fatal(err)
	}
	// 列表按 id 倒序：先创建“开发环境”，后创建“one hour”，故“one hour”在前。
	if len(aliceKeys) != 2 || aliceKeys[0].Name != "one hour" || aliceKeys[1].Name != "开发环境" {
		t.Fatalf("unexpected alice list: %+v", aliceKeys)
	}
	// Alice 列表条目不得出现 Bob 的 ID，也不得携带 APIKey 明文字段。
	for _, item := range aliceKeys {
		if item.ID == bobKey.ID || item.APIKey != "" {
			t.Fatalf("alice list leaked data: %+v", item)
		}
	}
	var bobKeys []apiKeyDTO
	// Bob 的列表只能看到自己创建的一条 Key，验证查询按用户过滤。
	bobListRec := env.request("GET", path, bobAuth, "", nil)
	if err := json.Unmarshal(decodeEnvelope(t, bobListRec).Data, &bobKeys); err != nil || len(bobKeys) != 1 || bobKeys[0].ID != bobKey.ID {
		t.Fatalf("bob list leaked: %+v, %v", bobKeys, err)
	}

	detailRec := env.request("GET", path+"/"+itoa(created.ID), aliceAuth, "", nil)
	// 详情响应返回元数据但不包含明文 api_key 字段。
	if detailRec.Code != http.StatusOK || strings.Contains(detailRec.Body.String(), `"api_key"`) {
		t.Fatalf("unexpected detail response: %d %s", detailRec.Code, detailRec.Body.String())
	}
	var detail apiKeyDTO
	if err := json.Unmarshal(decodeEnvelope(t, detailRec).Data, &detail); err != nil {
		t.Fatal(err)
	}
	// 详情 ID 与 key_prefix 必须与创建响应一致。
	if detail.ID != created.ID || detail.KeyPrefix != created.KeyPrefix {
		t.Fatalf("unexpected detail: %+v", detail)
	}
	// 路径 ID 语义：跨用户与不存在（含 0）均为 404，非数字 ID 在解析阶段返回 400。
	for _, tc := range []struct {
		name, path, auth string
		status           int
	}{
		{"cross user detail", path + "/" + itoa(created.ID), bobAuth, 404},
		{"missing detail", path + "/99999", aliceAuth, 404},
		{"invalid id", path + "/abc", aliceAuth, 400},
		{"zero id", path + "/0", aliceAuth, 404},
	} {
		t.Run(tc.name, func(t *testing.T) {
			rec := env.request("GET", tc.path, tc.auth, "", nil)
			if rec.Code != tc.status {
				t.Fatalf("got %d %s, want %d", rec.Code, rec.Body.String(), tc.status)
			}
		})
	}

	// 跨用户删除返回 404；本人删除返回 data=null 的统一信封，重复删除仍返回 200 且记录保持 revoked。
	if rec := env.request("DELETE", path+"/"+itoa(created.ID), bobAuth, "", nil); rec.Code != http.StatusNotFound {
		t.Fatalf("cross user delete: %d %s", rec.Code, rec.Body.String())
	}
	rec = env.request("DELETE", path+"/"+itoa(created.ID), aliceAuth, "", nil)
	if rec.Code != http.StatusOK || rec.Body.String() != `{"code":0,"message":"ok","data":null}` {
		t.Fatalf("delete failed: %d %s", rec.Code, rec.Body.String())
	}
	// 重复 DELETE 仍返回 200，撤销操作幂等。
	if rec := env.request("DELETE", path+"/"+itoa(created.ID), aliceAuth, "", nil); rec.Code != http.StatusOK {
		t.Fatalf("idempotent delete failed: %d %s", rec.Code, rec.Body.String())
	}
	// 撤销采用软删除：记录仍存在且状态为 revoked，供审计及历史 Usage 关联保留。
	revoked, err := env.keys.Get(t.Context(), userAlice, created.ID)
	if err != nil || revoked.Status != model.APIKeyStatusRevoked {
		t.Fatalf("key was not revoked: %+v, %v", revoked, err)
	}
}

// TestAPIKeyModelAuth 验证推理端点接受有效用户 API Key，并拒绝缺失、畸形、旧前缀、未知、撤销与过期 Key，同时接受已登记的不透明用户 ID。
func TestAPIKeyModelAuth(t *testing.T) {
	env := newTestEnv(t, 60, nil, zap.NewNop())

	// 空 JSON 缺少 messages，进入服务层输入校验后返回 400；能到该分支说明 API Key 鉴权已通过。
	validKey, _ := env.createKey(userAlice, "valid", 0)
	if rec := env.request("POST", "/v1/chat/completions", "Bearer "+validKey, "{}", nil); rec.Code != http.StatusBadRequest {
		t.Fatalf("valid key should pass auth and fail provider validation: %d %s", rec.Code, rec.Body.String())
	}

	// 表驱动覆盖请求头缺失、非 Bearer、旧 sk- 前缀与伪造的合法形状 mg_ Key，全部应为 401。
	for _, tc := range []struct{ name, auth string }{
		{"missing", ""},
		{"malformed header", "Basic abc"},
		{"old sk prefix", "Bearer sk-AAAA"},
		{"unknown key", "Bearer mg_" + strings.Repeat("A", 43)},
	} {
		t.Run(tc.name, func(t *testing.T) {
			rec := env.request("POST", "/v1/chat/completions", tc.auth, "{}", nil)
			if rec.Code != http.StatusUnauthorized {
				t.Fatalf("got %d %s, want 401", rec.Code, rec.Body.String())
			}
		})
	}

	// 已撤销 Key。
	// 先创建再撤销，直接调用服务确保数据库中记录状态为 revoked。
	revokedKey, revokedID := env.createKey(userAlice, "revoked", 0)
	if err := env.keys.Delete(t.Context(), userAlice, revokedID); err != nil {
		t.Fatal(err)
	}
	if rec := env.request("POST", "/v1/chat/completions", "Bearer "+revokedKey, "{}", nil); rec.Code != http.StatusUnauthorized {
		t.Fatalf("revoked key accepted: %d %s", rec.Code, rec.Body.String())
	}

	// 已过期 Key。
	// 不等待真实过期，直接把有效期改到一分钟前模拟过期 Key。
	expiredKey, expiredID := env.createKey(userAlice, "expired", 3600)
	if err := env.db.Model(&model.APIKey{}).Where("id = ?", expiredID).Update("expires_at", time.Now().UTC().Add(-time.Minute)).Error; err != nil {
		t.Fatal(err)
	}
	if rec := env.request("POST", "/v1/chat/completions", "Bearer "+expiredKey, "{}", nil); rec.Code != http.StatusUnauthorized {
		t.Fatalf("expired key accepted: %d %s", rec.Code, rec.Body.String())
	}

	// 已登记的用户也可使用不透明 ID；鉴权以 Key 的真实归属为准。
	// opaque-user 已预置为启用账号；该 Key 归属其 user_id，而非按 UUID 解析。
	opaqueKey, _ := env.createKey("opaque-user", "opaque", 0)
	// 400 同样说明鉴权已通过并进入请求校验阶段。
	if rec := env.request("POST", "/v1/chat/completions", "Bearer "+opaqueKey, "{}", nil); rec.Code != http.StatusBadRequest {
		t.Fatalf("opaque user key should pass auth and fail provider validation: %d %s", rec.Code, rec.Body.String())
	}
}

// TestCORSPreflight 覆盖浏览器 OPTIONS 预检：任一允许方法都应返回 204 空体、正确的跨域头与访问日志，且在认证和限流前结束、不写入 Redis。
func TestCORSPreflight(t *testing.T) {
	// 对 GET/POST/PATCH/DELETE/OPTIONS 逐个发起预检，验证 Access-Control-Request-Method 支持全部允许方法。
	for _, method := range []string{http.MethodGet, http.MethodPost, http.MethodPatch, http.MethodDelete, http.MethodOptions} {
		t.Run(method, func(t *testing.T) {
			// 每个子测试使用独立 observer 日志器和全新内存环境，断言预检也被请求生命周期记录一次访问日志。
			core, logs := observer.New(zap.InfoLevel)
			env := newTestEnv(t, 60, nil, zap.New(core))

			// 构造标准浏览器预检请求，同时申请网关需要的认证、关联与计量请求头。
			req := httptest.NewRequest(http.MethodOptions, env.managementPath(), nil)
			req.Header.Set("Origin", "https://agent.example")
			req.Header.Set("Access-Control-Request-Method", method)
			req.Header.Set("Access-Control-Request-Headers", "authorization,content-type,x-run-id,x-call-id,x-usage-mode")
			rec := httptest.NewRecorder()
			env.engine.ServeHTTP(rec, req)

			h := rec.Result().Header
			// 预检必须在认证与限流之前由 CORS 中间件直接结束：204 空体，且 Redis 中没有任何限流/选择键。
			if rec.Code != http.StatusNoContent || rec.Body.Len() != 0 || len(env.redis.Keys()) != 0 {
				t.Fatalf("unexpected preflight response: %d %s keys=%v", rec.Code, rec.Body, env.redis.Keys())
			}
			// 允许任意来源但不允许携带凭据，符合 Bearer Token 而非 Cookie 的认证模型。
			if h.Get("Access-Control-Allow-Origin") != "*" || h.Get("Access-Control-Allow-Credentials") != "" {
				t.Fatalf("unexpected origin policy: %v", h)
			}
			// 响应允许的方法列表按逗号拆分后逐项核对包含全部契约方法，避免依赖序列化顺序。
			allowedMethods := make(map[string]bool)
			for _, item := range strings.Split(h.Get("Access-Control-Allow-Methods"), ",") {
				allowedMethods[strings.TrimSpace(item)] = true
			}
			for _, expected := range []string{
				http.MethodGet, http.MethodPost, http.MethodPatch, http.MethodDelete, http.MethodOptions,
			} {
				if !allowedMethods[expected] {
					t.Errorf("method %s not allowed: %v", expected, allowedMethods)
				}
			}
			// 允许头大小写不敏感，必须覆盖 Authorization、Content-Type、X-Run-ID、X-Call-ID 与 X-Usage-Mode。
			allowed := strings.ToLower(h.Get("Access-Control-Allow-Headers"))
			for _, name := range []string{"authorization", "content-type", "x-run-id", "x-call-id", "x-usage-mode"} {
				if !strings.Contains(allowed, name) {
					t.Errorf("missing %s in allowed headers: %v", name, allowed)
				}
			}
			// 预检仍由最外层 RequestLifecycle 生成 X-Request-ID，并记录唯一一条含相同 request_id 与 status 的访问日志。
			entries := logs.FilterMessage("http request").All()
			id := h.Get("X-Request-ID")
			if id == "" || len(entries) != 1 || entries[0].ContextMap()["request_id"] != id || entries[0].ContextMap()["status"] != int64(rec.Code) {
				t.Fatalf("unexpected preflight access log: %v", entries)
			}
		})
	}
}

// TestCORSActualRequests 验证带 Origin 的实际请求在成功、认证失败与 404 路径上都返回统一 CORS 策略和完整的可暴露响应头列表。
func TestCORSActualRequests(t *testing.T) {
	env := newTestEnv(t, 60, nil, zap.NewNop())
	// 覆盖公开健康检查、JWT 管理、API Key 推理以及已删除/未知路径，状态码同时保护各路由现有语义。
	for _, tc := range []struct {
		method, path string
		status       int
	}{
		{"GET", "/health", 200},
		{"GET", env.managementPath(), 401},
		{"POST", "/v1/chat/completions", 401},
		{"GET", "/public/api-key", 404},
		{"GET", "/missing", 404},
	} {
		t.Run(tc.method+" "+tc.path, func(t *testing.T) {
			// 非预检的实际跨域请求带 Origin 但不带 Authorization，按各端点既有认证结果返回。
			req := httptest.NewRequest(tc.method, tc.path, nil)
			req.Header.Set("Origin", "https://agent.example")
			rec := httptest.NewRecorder()
			env.engine.ServeHTTP(rec, req)
			h := rec.Result().Header
			// 所有响应都必须允许任意来源，并精确暴露五个可供浏览器读取的网关头（大小写不敏感匹配）。
			if rec.Code != tc.status || h.Get("Access-Control-Allow-Origin") != "*" ||
				!strings.EqualFold(h.Get("Access-Control-Expose-Headers"), "X-Request-ID,Retry-After,X-Run-ID,X-Call-ID,X-ModelGate-Context") {
				t.Fatalf("unexpected cross-origin response: %d %v %s", rec.Code, h, rec.Body.String())
			}
		})
	}
}

// newProxyEnv 基于指定上游 BaseURL 构造 test Provider 的真实反向代理，并清理空闲连接、注入现有测试环境；limit 为每分钟限流额度。
func newProxyEnv(t *testing.T, baseURL string, limit int, log *zap.Logger) *testEnv {
	t.Helper()
	transport := proxy.SharedTransport()
	t.Cleanup(transport.CloseIdleConnections)
	handler, err := proxy.NewProxy(proxy.Config{
		Provider: provider.OpenCodeGo,
		BaseURL:  baseURL,
		APIKey:   "upstream-secret",
	}, transport, log)
	if err != nil {
		t.Fatal(err)
	}
	return newTestEnv(t, limit, map[string]http.Handler{provider.OpenCodeGo: handler}, log)
}

// TestForwarding 覆盖模型转发全链路：路径与查询串保留、模型参数编译与敏感头隔离、上游认证替换、响应状态/头/错误归一化、CORS 防泄漏、计量响应与访问日志关联。
func TestForwarding(t *testing.T) {
	// 客户端发送 max_output_tokens，期望网关按模型参数配置改写为上游接受的 max_tokens。
	const payload = `{"model":"test-model","max_output_tokens":4096,"reasoning":"off","messages":[{"role":"user","content":"hello"}]}`
	// 分别验证 200 成功透传、429 限流与 500 上游错误三种状态分支。
	for _, status := range []int{200, 429, 500} {
		t.Run(http.StatusText(status), func(t *testing.T) {
			// 上游记录实际收到的请求并返回带自定义头、CORS 头和 body 的响应，覆盖成功与错误路径。
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				body, err := io.ReadAll(r.Body)
				if err != nil {
					t.Error(err)
				}
				// 反向代理只保留供应商接口路径与原始查询串：重复 tag 参数顺序及 %2B 编码都不能被改写。
				if r.Method != "POST" || r.URL.Path != "/handler/v1/chat/completions" || r.URL.RawQuery != "tag=a&tag=b&value=x%2By" {
					t.Errorf("unexpected upstream request: %s %s", r.Method, r.URL)
				}
				var forwarded map[string]json.RawMessage
				if err := json.Unmarshal(body, &forwarded); err != nil {
					t.Errorf("request body is not JSON: %s", body)
				} else if string(forwarded["model"]) != `"test-model"` || string(forwarded["max_tokens"]) != "4096" {
					// 上游只应看到模型参数映射后的 max_tokens，且客户端发送的 max_output_tokens 必须被剥离；本用例 payload 未包含 context_window，该缺失断言仅作防御。
					t.Errorf("unexpected forwarded request body: %s", body)
				} else if _, ok := forwarded["context_window"]; ok {
					t.Errorf("context_window leaked upstream: %s", body)
				} else if _, ok := forwarded["max_output_tokens"]; ok {
					t.Errorf("max_output_tokens leaked upstream: %s", body)
				}
				// 客户端 API Key 已被替换为服务端配置的供应商密钥。
				if r.Header.Get("Authorization") != "Bearer upstream-secret" {
					t.Error("upstream authorization was not replaced")
				}
				// 客户端设置的敏感头（Cookie、X-Api-Key、Proxy-Authorization、X-Forwarded-For）与调用关联头 X-Run-ID/X-Call-ID 不得透传上游；认证头在上方单独验证替换，X-Provider 未由客户端注入，仅作防御性断言。
				for _, name := range []string{"X-Provider", "X-Run-ID", "X-Call-ID", "Cookie", "X-Api-Key", "Proxy-Authorization", "X-Forwarded-For"} {
					if r.Header.Get(name) != "" {
						t.Errorf("client header leaked: %s", name)
					}
				}
				// 出站请求固定声明 JSON 请求体并接受 JSON 或 SSE 响应。
				if r.Header.Get("Content-Type") != "application/json" || r.Header.Get("Accept") != "application/json, text/event-stream" {
					t.Errorf("unexpected upstream content headers: %v", r.Header)
				}
				// 上游故意写入自有 X-Request-ID 与 CORS 头，验证网关会剥离而不是透传。
				w.Header().Set("Content-Type", "application/json")
				w.Header().Set("X-Upstream", "preserved")
				w.Header().Set("X-Request-ID", "upstream-id")
				w.Header().Set("Access-Control-Allow-Origin", "https://upstream.example")
				w.Header().Set("Access-Control-Allow-Credentials", "true")
				w.Header().Set("Access-Control-Expose-Headers", "X-Upstream")
				w.WriteHeader(status)
				_, _ = io.WriteString(w, `{"result":"unchanged"}`)
			}))
			defer upstream.Close()

			// 启用 Debug 日志观察者以便同时校验 model request 与访问日志的请求 ID 关联。
			core, logs := observer.New(zap.DebugLevel)
			// 代理基地址带 /handler/v1/ 前缀，验证目标路径拼接而非覆盖客户端查询参数。
			env := newProxyEnv(t, upstream.URL+"/handler/v1/", 60, zap.New(core))
			apiKey, keyID := env.createKey(userAlice, "forward", 0)

			// 客户端携带重复查询参数、编码加号、Origin、敏感头与调用关联头，直接进入完整路由链。
			req := httptest.NewRequestWithContext(t.Context(), "POST", "/v1/chat/completions?tag=a&tag=b&value=x%2By", strings.NewReader(payload))
			req.Header.Set("Origin", "https://agent.example")
			// 模拟客户端 Cookie、API Key 与代理认证等敏感凭据，它们绝不能泄露给上游。
			for _, name := range []string{"Cookie", "X-Api-Key", "Proxy-Authorization", "X-Forwarded-For"} {
				req.Header.Set(name, "client-secret")
			}
			req.Header.Set("Authorization", "Bearer "+apiKey)
			req.Header.Set("X-Run-ID", "echo-run")
			req.Header.Set("X-Call-ID", "echo-call")
			rec := httptest.NewRecorder()
			env.engine.ServeHTTP(rec, req)
			// 上游状态码必须原样透传，不能用统一的 200 覆盖限流或上游故障。
			if rec.Code != status {
				t.Fatalf("upstream response status changed: %d %v %s; logs: %v", rec.Code, rec.Header(), rec.Body.String(), logs.All())
			}
			// 2xx 响应保留安全的自定义上游头；非 2xx 错误体被重建，上游头必须全部丢弃以防泄漏。
			if status == http.StatusOK && rec.Header().Get("X-Upstream") != "preserved" {
				t.Fatalf("success response lost safe upstream header: %v", rec.Header())
			}
			if status != http.StatusOK && rec.Header().Get("X-Upstream") != "" {
				t.Fatalf("error response leaked upstream headers: %v", rec.Header())
			}
			// CallHeaders 中间件在进入代理前回显调用关联头；断言只验证响应携带客户端传入值，mock 上游未写同名头，不证明抵御上游覆盖。
			if rec.Header().Get("X-Run-ID") != "echo-run" || rec.Header().Get("X-Call-ID") != "echo-call" {
				t.Fatalf("call headers were not echoed: %v", rec.Header())
			}
			if status == http.StatusOK {
				var responseBody map[string]json.RawMessage
				// 成功 JSON 保留上游业务字段，并由计量层补充估算 usage（不改变 result 内容）。
				if err := json.Unmarshal(rec.Body.Bytes(), &responseBody); err != nil || string(responseBody["result"]) != `"unchanged"` {
					t.Fatalf("upstream success body changed: %d %s", rec.Code, rec.Body.String())
				}
				if _, ok := responseBody["usage"]; !ok {
					t.Fatalf("missing estimated usage in success response: %s", rec.Body.String())
				}
			} else {
				// 非 2xx 错误体被归一化为 OpenAI 错误格式，保留原状态并分类 429/500，隐藏上游原始 body。
				wantError := map[int]string{
					http.StatusTooManyRequests:     `{"error":{"message":"upstream returned status 429","type":"rate_limit_error"}}`,
					http.StatusInternalServerError: `{"error":{"message":"upstream returned status 500","type":"upstream_error"}}`,
				}
				if rec.Body.String() != wantError[status] {
					t.Fatalf("upstream error was not normalized: %s", rec.Body.String())
				}
			}
			h := rec.Result().Header
			// 上游写入的 CORS 头被剥离，客户端只看到网关的一份 Allow-Origin * 与唯一 Expose-Headers。
			if h.Get("Access-Control-Allow-Origin") != "*" || h.Get("Access-Control-Allow-Credentials") != "" || len(h.Values("Access-Control-Expose-Headers")) != 1 {
				t.Fatalf("upstream CORS headers leaked: %v", h)
			}
			// 访问日志恰好一条，status 与响应一致，证明生命周期中间件覆盖代理成功与错误路径。
			entries := logs.FilterMessage("http request").All()
			if len(entries) != 1 || entries[0].ContextMap()["status"] != int64(status) {
				t.Fatalf("missing access log: %v", entries)
			}
			id := rec.Header().Get("X-Request-ID")
			// 请求 ID 必须由网关生成且唯一，不能沿用上游响应中的 upstream-id。
			if id == "" || id == "upstream-id" || len(rec.Header().Values("X-Request-ID")) != 1 {
				t.Fatalf("invalid gateway request ID: %v", rec.Header().Values("X-Request-ID"))
			}
			// 访问日志绑定实际供应商、未中断标记与实际认证用户/API Key ID。
			fields := entries[0].ContextMap()
			if fields["provider"] != provider.OpenCodeGo || fields["response_interrupted"] != false || fields["user_id"] != userAlice || fields["api_key_id"] != keyID {
				t.Fatalf("unexpected access fields: %v", fields)
			}
			// 响应头中的 X-Request-ID 必须与访问日志的 request_id 一致，便于端到端追踪。
			if fields["request_id"] != id {
				t.Fatalf("access request ID differs from response: %v", fields)
			}
			// 所有 model request 调试日志也必须携带同一请求 ID，便于关联具体模型调用。
			for _, entry := range logs.FilterMessage("model request").All() {
				if entry.ContextMap()["request_id"] != id {
					t.Fatalf("model request ID differs: %v", entry.ContextMap())
				}
			}
		})
	}
}

// TestUpstreamConnectionFailure 验证上游连接失败被映射为 502 OpenAI 错误体，并记录带请求 ID 与供应商字段的错误日志。
func TestUpstreamConnectionFailure(t *testing.T) {
	// 启动后立即关闭测试服务器，获得确定无监听者的上游 URL 以稳定触发连接拒绝。
	upstream := httptest.NewServer(http.NotFoundHandler())
	upstream.Close()
	core, logs := observer.New(zap.DebugLevel)
	env := newProxyEnv(t, upstream.URL, 60, zap.New(core))
	apiKey, _ := env.createKey(userAlice, "proxy-error", 0)

	req := httptest.NewRequestWithContext(t.Context(), "POST", "/v1/chat/completions", strings.NewReader(`{"model":"test-model","reasoning":"off","messages":[{"role":"user","content":"hi"}]}`))
	req.Header.Set("Authorization", "Bearer "+apiKey)
	rec := httptest.NewRecorder()
	env.engine.ServeHTTP(rec, req)

	// 传输层失败必须返回统一 502 及固定错误文案与 upstream_error 分类。
	const want = `{"error":{"message":"upstream request failed","type":"upstream_error"}}`
	if rec.Code != http.StatusBadGateway || rec.Body.String() != want {
		t.Fatalf("unexpected gateway error: %d %s", rec.Code, rec.Body.String())
	}
	// 代理错误处理器记录一条 Error 级别 upstream request failed 日志，并附实际供应商。
	entries := logs.FilterMessage("upstream request failed").All()
	if len(entries) != 1 || entries[0].Level != zap.ErrorLevel || entries[0].ContextMap()["provider"] != provider.OpenCodeGo {
		t.Fatalf("missing upstream error log: %v", entries)
	}
	// 响应头请求 ID 与错误日志 request_id 相同，保证客户端可凭 ID 排查上游故障。
	if id := rec.Header().Get("X-Request-ID"); id == "" || entries[0].ContextMap()["request_id"] != id {
		t.Fatalf("upstream error log missing request ID %q: %v", id, entries)
	}
}

// TestSSEFlushesBeforeUpstreamCompletes 验证流式真实网络中首个 SSE 事件在上游尚未完成时即刷新到客户端，且最终流字节不被计量层改写或注入 usage。
func TestSSEFlushesBeforeUpstreamCompletes(t *testing.T) {
	// 上游先发送一个完整事件后阻塞，release 控制尾事件与 [DONE]，用于证明首事件未被缓冲到流结束。
	const first = "event: token\nid: 1\ndata: {\"text\":\"hello\"}\n\n"
	const last = "data: [DONE]\n\n"
	release := make(chan struct{})
	// 5 秒超时避免代理缓冲或清理回归导致测试永久挂起。
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	// 上游声明 SSE 类型并把首事件 Flush 到连接；随后等待释放或客户端断连，尊重请求上下文取消。
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream; charset=utf-8")
		_, _ = io.WriteString(w, first)
		w.(http.Flusher).Flush()
		select {
		case <-release:
			_, _ = io.WriteString(w, last)
		case <-r.Context().Done():
		}
	}))
	t.Cleanup(upstream.Close)
	// 使用真实 httptest.Server 承载 Gin 引擎，才能验证 HTTP 层的逐块 Flush；上游 BaseURL 的 /v1 前缀拼出对话接口路径。
	env := newProxyEnv(t, upstream.URL+"/v1", 60, zap.NewNop())
	apiKey, _ := env.createKey(userAlice, "sse", 0)
	gateway := httptest.NewServer(env.engine)
	t.Cleanup(gateway.Close)
	// 注册清理顺序按 LIFO 执行：超时取消先释放等待的客户端与上游连接，再关闭两个测试服务器。
	t.Cleanup(cancel)

	// 通过真实客户端发起 stream=true 请求，读取响应体时直接观察逐事件到达时序。
	req, err := http.NewRequestWithContext(ctx, "POST", gateway.URL+"/v1/chat/completions", strings.NewReader(`{"model":"test-model","stream":true,"reasoning":"off","messages":[{"role":"user","content":"hi"}]}`))
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Authorization", "Bearer "+apiKey)
	resp, err := gateway.Client().Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	// 状态 200 且代理为 SSE 注入 X-Accel-Buffering: no 关闭下游缓冲提示。
	if resp.StatusCode != http.StatusOK || resp.Header.Get("X-Accel-Buffering") != "no" {
		body, _ := io.ReadAll(resp.Body)
		t.Fatalf("unexpected SSE response: %d %v %s", resp.StatusCode, resp.Header, body)
	}
	buf := make([]byte, len(first))
	// 精确读取首事件长度：若网关缓冲到上游完成，ReadFull 会阻塞直至 5 秒超时。
	if _, err := io.ReadFull(resp.Body, buf); err != nil {
		t.Fatalf("first event buffered: %v", err)
	}
	// 首事件字节必须原样转发，不得被解析器改写或重新序列化。
	if string(buf) != first {
		t.Fatalf("SSE event changed: %q", buf)
	}
	// 放行上游尾事件与 [DONE]，再读取剩余字节；结束后流必须以 [DONE] 结尾且不包含 usage_source 注入字段。
	close(release)
	rest, err := io.ReadAll(resp.Body)
	if err != nil || !strings.HasSuffix(string(rest), last) || strings.Contains(string(rest), `"usage_source"`) {
		t.Fatalf("SSE ending was changed or usage was injected: %q, %v", rest, err)
	}
}

// TestClientDisconnectCancelsUpstream 验证客户端中断 SSE 响应体后，网关将请求取消信号传播给上游连接，避免上游继续生成而泄漏资源。
func TestClientDisconnectCancelsUpstream(t *testing.T) {
	// canceled 由上游在观察到请求 Context 取消后关闭，作为取消信号已传播的同步证据。
	canceled := make(chan struct{})
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	// 上游先发送 ready 事件并刷新，然后阻塞等待客户端取消；只有网关真正关闭上游请求才会退出。
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = io.WriteString(w, "data: ready\n\n")
		w.(http.Flusher).Flush()
		<-r.Context().Done()
		close(canceled)
	}))
	t.Cleanup(upstream.Close)
	// 同样走真实 HTTP 网关服务器，确保客户端断开表现为底层连接关闭而非记录器模拟。
	env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
	apiKey, _ := env.createKey(userAlice, "disconnect", 0)
	gateway := httptest.NewServer(env.engine)
	t.Cleanup(gateway.Close)
	t.Cleanup(cancel)

	// 发起流式请求并先读取首个事件，确认上游 handler 已进入等待取消状态。
	req, err := http.NewRequestWithContext(ctx, "POST", gateway.URL+"/v1/chat/completions", strings.NewReader(`{"model":"test-model","stream":true,"reasoning":"off","messages":[{"role":"user","content":"hi"}]}`))
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Authorization", "Bearer "+apiKey)
	resp, err := gateway.Client().Do(req)
	if err != nil {
		t.Fatal(err)
	}
	// 非 200 时关闭响应体并带上正文失败，帮助定位转发或鉴权问题。
	if resp.StatusCode != http.StatusOK {
		body, _ := io.ReadAll(resp.Body)
		_ = resp.Body.Close()
		t.Fatalf("unexpected SSE status: %d %s", resp.StatusCode, body)
	}
	buf := make([]byte, len("data: ready\n\n"))
	if _, err := io.ReadFull(resp.Body, buf); err != nil {
		_ = resp.Body.Close()
		t.Fatal(err)
	}
	// 读满 ready 事件证明响应流已建立且首事件已输出；上游随后阻塞等待取消，此时关闭客户端响应体模拟断连。
	_ = resp.Body.Close()
	// 等待上游 Context 取消或 5 秒超时；前者证明取消传播成功，超时则说明上游被悬挂。
	select {
	case <-canceled:
	case <-ctx.Done():
		t.Fatal("client disconnect did not cancel upstream")
	}
}

// TestRecovery 覆盖 RequestLifecycle 对 panic 的恢复：响应未写出时返回 500 信封，已写出部分响应时保持原内容并标记中断，同时验证 CORS、请求 ID 与日志关联。
func TestRecovery(t *testing.T) {
	// 分别模拟处理器在写响应前与写出部分响应后 panic，验证两种终态处理。
	for _, written := range []bool{false, true} {
		// 子测试名直观标识 panic 发生时响应是否已写出。
		name := "before response"
		if written {
			name = "after response"
		}
		t.Run(name, func(t *testing.T) {
			// Debug 日志观察者同时捕获 panic recovered 与 http request 两条日志。
			core, logs := observer.New(zap.DebugLevel)
			env := newTestEnv(t, 60, nil, zap.New(core))
			// 路由在 router.New 之后注册，仍继承引擎已挂载的 RequestLifecycle、CORS 等全局中间件。
			env.engine.GET("/panic", func(c *gin.Context) {
				// written 分支先写出 200 与部分正文，再触发 panic；未写分支直接 panic。
				if written {
					c.String(200, "partial")
				}
				panic("test panic")
			})
			rec := httptest.NewRecorder()
			// 携带 Origin 触发 CORS 中间件提前设头，验证 panic 恢复不会丢失跨域头。
			req := httptest.NewRequest(http.MethodGet, "/panic", nil)
			req.Header.Set("Origin", "https://agent.example")
			env.engine.ServeHTTP(rec, req)
			// CORS 中间件在处理器之前运行，panic 恢复后响应仍应保留 Allow-Origin: *。
			if rec.Result().Header.Get("Access-Control-Allow-Origin") != "*" {
				t.Fatal("missing CORS header after panic")
			}
			if written {
				// 响应已写出时恢复逻辑不得追加错误 JSON 或修改状态码，保留原始 partial 内容。
				if rec.Code != 200 || rec.Body.String() != "partial" {
					t.Fatalf("recovery appended to written response: %d %s", rec.Code, rec.Body.String())
				}
			} else if rec.Code != 500 || rec.Body.String() != `{"code":500,"message":"internal server error","data":null}` {
				// 尚未写响应时返回标准 500 统一信封错误体。
				t.Fatalf("unexpected panic response: %d %s", rec.Code, rec.Body.String())
			}
			// 普通 panic 必须记录一条 Error 级别的 panic recovered 日志。
			entries := logs.FilterMessage("panic recovered").All()
			if len(entries) != 1 || entries[0].Level != zap.ErrorLevel {
				t.Fatalf("missing panic log: %v", entries)
			}
			id := rec.Header().Get("X-Request-ID")
			access := logs.FilterMessage("http request").All()
			// 响应头请求 ID、panic 日志与访问日志三者必须一致，便于关联故障。
			if id == "" || len(access) != 1 || entries[0].ContextMap()["request_id"] != id || access[0].ContextMap()["request_id"] != id {
				t.Fatalf("logs must share request ID %q: %v", id, logs.All())
			}
			// 访问日志的 response_interrupted 精确反映 panic 是否发生在响应写出之后。
			if access[0].ContextMap()["response_interrupted"] != written {
				t.Fatalf("unexpected access log: %v", access[0].ContextMap())
			}
		})
	}
}

// TestRecoveryUsesEnvelopeForNormalRoute 验证普通非聊天路由 panic 后按统一接口信封返回 500，而不是 OpenAI 错误体。
func TestRecoveryUsesEnvelopeForNormalRoute(t *testing.T) {
	env := newTestEnv(t, 60, nil, zap.NewNop())
	// 在默认 router 上追加会 panic 的普通 GET 路由，不启用 OpenAI 错误协议标记。
	env.engine.GET("/panic-custom", func(*gin.Context) {
		panic("test panic")
	})
	rec := httptest.NewRecorder()
	// 直接调用引擎触发恢复分支；该路由未设置 OpenAI 错误标记，应使用普通信封。
	env.engine.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/panic-custom", nil))
	// 精确断言 500 状态与 {code,message,data:null} 信封，保护错误协议选择。
	const want = `{"code":500,"message":"internal server error","data":null}`
	if rec.Code != http.StatusInternalServerError || rec.Body.String() != want {
		t.Fatalf("got %d %s, want 500 %s", rec.Code, rec.Body.String(), want)
	}
}

// TestRequestLifecyclePreservesAbortHandler 验证处理器 panic(http.ErrAbortHandler) 时的特殊中止语义：原样重抛给 net/http、不写响应体、不记作普通 panic，并仍记录中断的访问日志。
func TestRequestLifecyclePreservesAbortHandler(t *testing.T) {
	core, logs := observer.New(zap.DebugLevel)
	env := newTestEnv(t, 60, nil, zap.New(core))
	// http.ErrAbortHandler 是 net/http 约定用于中止连接/流而不返回错误响应的哨兵值。
	env.engine.GET("/abort", func(*gin.Context) {
		panic(http.ErrAbortHandler)
	})

	rec := httptest.NewRecorder()
	// 用带 recover 的包装函数调用 ServeHTTP，观察 RequestLifecycle 是否将哨兵原样重新 panic 出来。
	recovered := func() (recovered any) {
		defer func() {
			recovered = recover()
		}()
		env.engine.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/abort", nil))
		return nil
	}()
	// 恢复值必须仍是 http.ErrAbortHandler，任何包装或吞掉都会破坏 net/http 对中止连接的处理。
	if recovered != http.ErrAbortHandler {
		t.Fatalf("panic = %v, want http.ErrAbortHandler", recovered)
	}
	// 中止处理器不应写出任何响应正文，避免客户端读到伪造错误体。
	if rec.Body.Len() != 0 {
		t.Fatalf("abort handler wrote response body: %q", rec.Body.String())
	}
	// 即使中止连接，访问日志仍应由 defer 记录一次并标记 response_interrupted=true。
	access := logs.FilterMessage("http request").All()
	if len(access) != 1 || access[0].ContextMap()["response_interrupted"] != true {
		t.Fatalf("unexpected access log: %v", logs.All())
	}
	// 哨兵中止不是业务 panic，不得写入 panic recovered 错误日志或堆栈。
	if entries := logs.FilterMessage("panic recovered").All(); len(entries) != 0 {
		t.Fatalf("abort handler must not be logged as a recovered panic: %v", entries)
	}
}

// itoa 将 API Key 记录 ID 格式化为十进制字符串，供构造详情、重命名和删除路径。
func itoa(id int64) string {
	return strconv.FormatInt(id, 10)
}
