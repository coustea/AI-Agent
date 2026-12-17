// router_test.go 验证认证、API Key 管理、网关路由、CORS、日志、恢复及 JSON/SSE 转发。
package router_test

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	"github.com/coustea/ModelGate/internal/config"
	"github.com/coustea/ModelGate/internal/database"
	"github.com/coustea/ModelGate/internal/metering"
	"github.com/coustea/ModelGate/internal/middleware"
	"github.com/coustea/ModelGate/internal/model"
	"github.com/coustea/ModelGate/internal/proxy"
	"github.com/coustea/ModelGate/internal/response"
	"github.com/coustea/ModelGate/internal/router"
	"github.com/coustea/ModelGate/internal/service"
	"github.com/gin-gonic/gin"
	"github.com/golang-jwt/jwt/v5"
	"github.com/redis/go-redis/v9"
	"go.uber.org/zap"
	"go.uber.org/zap/zaptest/observer"
	"gorm.io/driver/sqlite"
	"gorm.io/gorm"
	gormlogger "gorm.io/gorm/logger"
)

const (
	testJWTSecret = "3f8a1c7e5d2b9046a1e8c4f7b2d9036a"
	userAlice     = "11111111-1111-1111-1111-111111111111"
	userBob       = "22222222-2222-2222-2222-222222222222"
	userCarol     = "33333333-3333-3333-3333-333333333333"
)

type testEnv struct {
	t       *testing.T
	db      *gorm.DB
	redis   *miniredis.Miniredis
	rdb     *redis.Client
	engine  *gin.Engine
	auth    *service.AuthService
	keys    *service.APIKeyService
	catalog *model.Catalog
	gateway *model.Gateway
	tokens  *metering.TokenEstimator
	usage   *metering.UsageRecorder
}

func testModelSpecs() map[string]config.ModelSpec {
	return map[string]config.ModelSpec{
		"test-model":    {Provider: "test", ContextWindow: 100000, MaxOutputTokens: 4096, Tokenizer: "heuristic", SupportsVision: true, SupportsTools: true},
		"a-model":       {Provider: "a", ContextWindow: 100000, MaxOutputTokens: 1024, Tokenizer: "heuristic", SupportsVision: false, SupportsTools: true},
		"bad-tokenizer": {Provider: "test", ContextWindow: 4096, MaxOutputTokens: 512, Tokenizer: "unsupported:xyz"},
		"small-model":   {Provider: "test", ContextWindow: 1000, MaxOutputTokens: 100, Tokenizer: "heuristic"},
		"thinking-model": {
			Provider: "test", UpstreamModel: "upstream-thinking", RequestProfile: "nemotron",
			ContextWindow: 8192, MaxOutputTokens: 2048, Tokenizer: "heuristic",
			Thinking: config.ThinkingConfig{
				Supported: true, DefaultEffort: "high",
				SupportedEfforts: []string{"none", "low", "medium", "high"},
			},
		},
	}
}

func newTestEnv(t *testing.T, limit int, proxies map[string]http.Handler, log *zap.Logger) *testEnv {
	t.Helper()
	dsn := "file:" + strings.NewReplacer("/", "_", " ", "_", "-", "_").Replace(t.Name()) + "?mode=memory&cache=shared"
	db, err := gorm.Open(sqlite.Open(dsn), &gorm.Config{Logger: gormlogger.Default.LogMode(gormlogger.Silent)})
	if err != nil {
		t.Fatal(err)
	}
	sqlDB, err := db.DB()
	if err != nil {
		t.Fatal(err)
	}
	sqlDB.SetMaxOpenConns(1)
	t.Cleanup(func() { _ = sqlDB.Close() })
	if err := database.Migrate(db); err != nil {
		t.Fatal(err)
	}
	auth, err := service.NewAuthService(testJWTSecret)
	if err != nil {
		t.Fatal(err)
	}
	keys, err := service.NewAPIKeyService(db, log)
	if err != nil {
		t.Fatal(err)
	}
	server := miniredis.RunT(t)
	rdb := redis.NewClient(&redis.Options{Addr: server.Addr()})
	t.Cleanup(func() { _ = rdb.Close() })
	catalog, err := model.NewCatalog(testModelSpecs(), map[string]config.Provider{
		"test": {},
		"a":    {},
	})
	if err != nil {
		t.Fatal(err)
	}
	tokens, err := metering.NewTokenEstimator(0.05)
	if err != nil {
		t.Fatal(err)
	}
	usage := &metering.UsageRecorder{DB: db, WriteTimeout: 5 * time.Second, Log: log}
	gateway := model.NewGateway(catalog, tokens, usage, proxies, log)
	engine := router.New(auth, keys, middleware.RateLimit(rdb, limit, time.Minute, log), gateway, usage, log)
	return &testEnv{t: t, db: db, redis: server, rdb: rdb, engine: engine, auth: auth, keys: keys, catalog: catalog, gateway: gateway, tokens: tokens, usage: usage}
}

func signJWT(t *testing.T, method jwt.SigningMethod, secret any, claims jwt.MapClaims) string {
	t.Helper()
	token, err := jwt.NewWithClaims(method, claims).SignedString(secret)
	if err != nil {
		t.Fatal(err)
	}
	return token
}

func (e *testEnv) token(userID string) string {
	e.t.Helper()
	now := time.Now()
	return signJWT(e.t, jwt.SigningMethodHS256, []byte(testJWTSecret), jwt.MapClaims{
		"sub":      userID,
		"username": "user",
		"email":    "user@example.com",
		"iat":      now.Unix(),
		"exp":      now.Add(time.Hour).Unix(),
	})
}

func (e *testEnv) createKey(userID, name string, expiresIn int64) (string, int64) {
	e.t.Helper()
	plain, record, err := e.keys.Create(e.t.Context(), userID, name, expiresIn)
	if err != nil {
		e.t.Fatal(err)
	}
	return plain, record.ID
}

func (e *testEnv) request(method, path, authorization, body string, headers map[string]string) *httptest.ResponseRecorder {
	e.t.Helper()
	var reader io.Reader
	if body != "" {
		reader = strings.NewReader(body)
	}
	req := httptest.NewRequestWithContext(e.t.Context(), method, path, reader)
	if authorization != "" {
		req.Header.Set("Authorization", authorization)
	}
	if body != "" {
		req.Header.Set("Content-Type", "application/json")
	}
	for name, value := range headers {
		req.Header.Set(name, value)
	}
	rec := httptest.NewRecorder()
	e.engine.ServeHTTP(rec, req)
	return rec
}

type envelope struct {
	Code    int             `json:"code"`
	Message string          `json:"message"`
	Data    json.RawMessage `json:"data"`
}

type apiKeyDTO struct {
	ID        int64      `json:"id"`
	Name      string     `json:"name"`
	KeyPrefix string     `json:"key_prefix"`
	Status    int16      `json:"status"`
	ExpiresAt *time.Time `json:"expires_at"`
	CreatedAt time.Time  `json:"created_at"`
	APIKey    string     `json:"api_key"`
}

func decodeEnvelope(t *testing.T, rec *httptest.ResponseRecorder) envelope {
	t.Helper()
	var body envelope
	if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil {
		t.Fatalf("decode response %q: %v", rec.Body.String(), err)
	}
	return body
}

func TestRoutesAndRemovedOldRoutes(t *testing.T) {
	env := newTestEnv(t, 60, nil, zap.NewNop())

	rec := env.request("GET", "/health", "", "", nil)
	if rec.Code != http.StatusOK || rec.Body.String() != `{"code":0,"message":"ok","data":{"status":"ok"}}` {
		t.Fatalf("unexpected health response: %d %s", rec.Code, rec.Body.String())
	}
	for _, tc := range []struct{ method, path string }{
		{"GET", "/public/api-key"},
		{"POST", "/admin/api-keys"},
		{"GET", "/v1/api-keys"},
		{"GET", "/missing"},
	} {
		rec := env.request(tc.method, tc.path, "Bearer invalid", "", nil)
		if tc.path == "/missing" {
			rec = env.request(tc.method, tc.path, "", "", nil)
		}
		if rec.Code != http.StatusNotFound || !strings.Contains(rec.Body.String(), `"route not found"`) {
			t.Fatalf("%s %s: got %d %s, want 404", tc.method, tc.path, rec.Code, rec.Body.String())
		}
	}
}

func TestJWTManagementAuth(t *testing.T) {
	env := newTestEnv(t, 60, nil, zap.NewNop())

	now := time.Now()
	makeClaims := func(sub string) jwt.MapClaims {
		return jwt.MapClaims{"sub": sub, "username": "alice", "email": "a@example.com", "iat": now.Unix(), "exp": now.Add(time.Hour).Unix()}
	}
	expired := makeClaims(userAlice)
	expired["exp"] = now.Add(-time.Minute).Unix()
	missingExp := makeClaims(userAlice)
	delete(missingExp, "exp")

	cases := []struct {
		name, authorization string
		status              int
		message             string
	}{
		{"missing header", "", 401, "Missing Authorization header"},
		{"wrong scheme", "Basic abc", 401, "Invalid Authorization header format"},
		{"missing token", "Bearer", 401, "Invalid Authorization header format"},
		{"extra token", "Bearer a b", 401, "Invalid Authorization header format"},
		{"malformed token", "Bearer not-a-jwt", 401, "Invalid or expired token"},
		{"wrong signature", "Bearer " + signJWT(t, jwt.SigningMethodHS256, []byte("wrong-secret-wrong-secret-123456"), makeClaims(userAlice)), 401, "Invalid or expired token"},
		{"expired", "Bearer " + signJWT(t, jwt.SigningMethodHS256, []byte(testJWTSecret), expired), 401, "Invalid or expired token"},
		{"missing exp", "Bearer " + signJWT(t, jwt.SigningMethodHS256, []byte(testJWTSecret), missingExp), 401, "Invalid or expired token"},
		{"hs512 rejected", "Bearer " + signJWT(t, jwt.SigningMethodHS512, []byte(testJWTSecret), makeClaims(userAlice)), 401, "Invalid or expired token"},
		{"none rejected", "Bearer " + signJWT(t, jwt.SigningMethodNone, jwt.UnsafeAllowNoneSignatureType, makeClaims(userAlice)), 401, "Invalid or expired token"},
		{"opaque subject accepted", "Bearer " + signJWT(t, jwt.SigningMethodHS256, []byte(testJWTSecret), makeClaims("missing-user")), 200, "ok"},
		{"empty subject rejected", "Bearer " + signJWT(t, jwt.SigningMethodHS256, []byte(testJWTSecret), makeClaims("  ")), 401, "Invalid or expired token"},
		{"valid", "Bearer " + env.token(userAlice), 200, "ok"},
		{"case insensitive scheme", "  bEaReR  " + env.token(userAlice) + "  ", 200, "ok"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			rec := env.request("GET", "/api-keys", tc.authorization, "", nil)
			body := decodeEnvelope(t, rec)
			if rec.Code != tc.status || body.Message != tc.message {
				t.Fatalf("got %d %s, want %d %q", rec.Code, rec.Body.String(), tc.status, tc.message)
			}
		})
	}

	// 模型调用接口不接受管理接口的 JWT。
	rec := env.request("POST", "/v1/chat/completions", "Bearer "+env.token(userAlice), "", nil)
	if rec.Code != http.StatusUnauthorized {
		t.Fatalf("model route accepted JWT: %d %s", rec.Code, rec.Body.String())
	}
}

func TestAPIKeyManagement(t *testing.T) {
	env := newTestEnv(t, 60, nil, zap.NewNop())
	aliceAuth := "Bearer " + env.token(userAlice)
	bobAuth := "Bearer " + env.token(userBob)

	// 创建永久 Key。
	rec := env.request("POST", "/api-keys", aliceAuth, `{"name":" 开发环境 ","expires_in":0}`, nil)
	if rec.Code != http.StatusCreated || rec.Header().Get("Cache-Control") != "no-store" {
		t.Fatalf("create failed: %d %v %s", rec.Code, rec.Header(), rec.Body.String())
	}
	if strings.Contains(rec.Body.String(), "key_hash") {
		t.Fatal("response must not expose key_hash")
	}
	body := decodeEnvelope(t, rec)
	var created apiKeyDTO
	if err := json.Unmarshal(body.Data, &created); err != nil {
		t.Fatal(err)
	}
	if created.ID == 0 || created.Name != "开发环境" || created.Status != database.APIKeyStatusActive ||
		created.ExpiresAt != nil || created.CreatedAt.IsZero() {
		t.Fatalf("unexpected created metadata: %+v", created)
	}
	if !strings.HasPrefix(created.APIKey, "mg_") || len(created.APIKey) != 46 || created.KeyPrefix != created.APIKey[:11] {
		t.Fatalf("unexpected key material: %+v", created)
	}
	digest := sha256.Sum256([]byte(created.APIKey))
	var stored database.APIKey
	if err := env.db.First(&stored, created.ID).Error; err != nil {
		t.Fatal(err)
	}
	if stored.KeyHash != hex.EncodeToString(digest[:]) || stored.UserID != userAlice {
		t.Fatalf("unexpected stored key: %+v", stored)
	}
	if strings.Contains(stored.KeyHash, created.APIKey) {
		t.Fatal("plaintext key stored in database")
	}

	// 参数校验。
	invalidCases := []struct {
		name, body, message string
	}{
		{"malformed json", `{bad`, "invalid request body"},
		{"missing expires_in", `{"name":"x"}`, "expires_in is required"},
		{"missing name", `{"expires_in":0}`, "name must be non-empty and at most 100 characters"},
		{"blank name", `{"name":"   ","expires_in":0}`, "name must be non-empty and at most 100 characters"},
		{"long name", `{"name":"` + strings.Repeat("a", 101) + `","expires_in":0}`, "name must be non-empty and at most 100 characters"},
		{"negative expires_in", `{"name":"x","expires_in":-1}`, "expires_in must be a valid non-negative integer"},
		{"overflow expires_in", `{"name":"x","expires_in":9223372037}`, "expires_in must be a valid non-negative integer"},
		{"wrong type expires_in", `{"name":"x","expires_in":"60"}`, "invalid request body"},
	}
	for _, tc := range invalidCases {
		t.Run(tc.name, func(t *testing.T) {
			rec := env.request("POST", "/api-keys", aliceAuth, tc.body, nil)
			body := decodeEnvelope(t, rec)
			if rec.Code != http.StatusBadRequest || body.Message != tc.message {
				t.Fatalf("got %d %s, want 400 %q", rec.Code, rec.Body.String(), tc.message)
			}
		})
	}

	// 正数有效期。
	before := time.Now().UTC()
	rec = env.request("POST", "/api-keys", aliceAuth, `{"name":"one hour","expires_in":3600}`, nil)
	if rec.Code != http.StatusCreated {
		t.Fatalf("create with expiration failed: %d %s", rec.Code, rec.Body.String())
	}
	body = decodeEnvelope(t, rec)
	var timed apiKeyDTO
	if err := json.Unmarshal(body.Data, &timed); err != nil {
		t.Fatal(err)
	}
	if timed.ExpiresAt == nil || timed.ExpiresAt.Before(before.Add(time.Hour-time.Second)) || timed.ExpiresAt.After(time.Now().UTC().Add(time.Hour+time.Second)) {
		t.Fatalf("unexpected expires_at: %v", timed.ExpiresAt)
	}

	// Bob 创建自己的 Key，Alice 看不到也读不到。
	bobRec := env.request("POST", "/api-keys", bobAuth, `{"name":"bob-key","expires_in":0}`, nil)
	if bobRec.Code != http.StatusCreated {
		t.Fatalf("bob create failed: %d %s", bobRec.Code, bobRec.Body.String())
	}
	var bobKey apiKeyDTO
	if err := json.Unmarshal(decodeEnvelope(t, bobRec).Data, &bobKey); err != nil {
		t.Fatal(err)
	}

	listRec := env.request("GET", "/api-keys", aliceAuth, "", nil)
	if listRec.Code != http.StatusOK || strings.Contains(listRec.Body.String(), `"api_key"`) || strings.Contains(listRec.Body.String(), "key_hash") {
		t.Fatalf("unexpected list response: %d %s", listRec.Code, listRec.Body.String())
	}
	var aliceKeys []apiKeyDTO
	if err := json.Unmarshal(decodeEnvelope(t, listRec).Data, &aliceKeys); err != nil {
		t.Fatal(err)
	}
	if len(aliceKeys) != 2 || aliceKeys[0].Name != "one hour" || aliceKeys[1].Name != "开发环境" {
		t.Fatalf("unexpected alice list: %+v", aliceKeys)
	}
	for _, item := range aliceKeys {
		if item.ID == bobKey.ID || item.APIKey != "" {
			t.Fatalf("alice list leaked data: %+v", item)
		}
	}

	detailRec := env.request("GET", "/api-keys/"+itoa(created.ID), aliceAuth, "", nil)
	if detailRec.Code != http.StatusOK || strings.Contains(detailRec.Body.String(), `"api_key"`) {
		t.Fatalf("unexpected detail response: %d %s", detailRec.Code, detailRec.Body.String())
	}
	var detail apiKeyDTO
	if err := json.Unmarshal(decodeEnvelope(t, detailRec).Data, &detail); err != nil {
		t.Fatal(err)
	}
	if detail.ID != created.ID || detail.KeyPrefix != created.KeyPrefix {
		t.Fatalf("unexpected detail: %+v", detail)
	}
	for _, tc := range []struct {
		name, path string
		status     int
	}{
		{"cross user detail", "/api-keys/" + itoa(bobKey.ID), 404},
		{"missing detail", "/api-keys/99999", 404},
		{"invalid id", "/api-keys/abc", 400},
		{"zero id", "/api-keys/0", 400},
	} {
		t.Run(tc.name, func(t *testing.T) {
			rec := env.request("GET", tc.path, aliceAuth, "", nil)
			if rec.Code != tc.status {
				t.Fatalf("got %d %s, want %d", rec.Code, rec.Body.String(), tc.status)
			}
		})
	}

	// 越权删除失败；删除自己的 Key 后不可继续调用；重复删除幂等。
	if rec := env.request("DELETE", "/api-keys/"+itoa(bobKey.ID), aliceAuth, "", nil); rec.Code != http.StatusNotFound {
		t.Fatalf("cross user delete: %d %s", rec.Code, rec.Body.String())
	}
	rec = env.request("DELETE", "/api-keys/"+itoa(created.ID), aliceAuth, "", nil)
	if rec.Code != http.StatusOK || rec.Body.String() != `{"code":0,"message":"ok","data":null}` {
		t.Fatalf("delete failed: %d %s", rec.Code, rec.Body.String())
	}
	if rec := env.request("DELETE", "/api-keys/"+itoa(created.ID), aliceAuth, "", nil); rec.Code != http.StatusOK {
		t.Fatalf("idempotent delete failed: %d %s", rec.Code, rec.Body.String())
	}
	revoked, err := env.keys.Get(t.Context(), userAlice, created.ID)
	if err != nil || revoked.Status != database.APIKeyStatusRevoked {
		t.Fatalf("key was not revoked: %+v, %v", revoked, err)
	}
}

func TestAPIKeyModelAuth(t *testing.T) {
	env := newTestEnv(t, 60, nil, zap.NewNop())

	validKey, _ := env.createKey(userAlice, "valid", 0)
	if rec := env.request("POST", "/v1/chat/completions", "Bearer "+validKey, "{}", nil); rec.Code != http.StatusBadRequest {
		t.Fatalf("valid key should pass auth and fail provider validation: %d %s", rec.Code, rec.Body.String())
	}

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
	revokedKey, revokedID := env.createKey(userAlice, "revoked", 0)
	if err := env.keys.Revoke(t.Context(), userAlice, revokedID); err != nil {
		t.Fatal(err)
	}
	if rec := env.request("POST", "/v1/chat/completions", "Bearer "+revokedKey, "{}", nil); rec.Code != http.StatusUnauthorized {
		t.Fatalf("revoked key accepted: %d %s", rec.Code, rec.Body.String())
	}

	// 已过期 Key。
	expiredKey, expiredID := env.createKey(userAlice, "expired", 3600)
	if err := env.db.Model(&database.APIKey{}).Where("id = ?", expiredID).Update("expires_at", time.Now().UTC().Add(-time.Minute)).Error; err != nil {
		t.Fatal(err)
	}
	if rec := env.request("POST", "/v1/chat/completions", "Bearer "+expiredKey, "{}", nil); rec.Code != http.StatusUnauthorized {
		t.Fatalf("expired key accepted: %d %s", rec.Code, rec.Body.String())
	}

	// 网关不查询用户表：没有对应用户记录的 user_id 只要 Key 自身有效即可通过鉴权。
	opaqueKey, _ := env.createKey("opaque-user", "opaque", 0)
	if rec := env.request("POST", "/v1/chat/completions", "Bearer "+opaqueKey, "{}", nil); rec.Code != http.StatusBadRequest {
		t.Fatalf("opaque user key should pass auth and fail provider validation: %d %s", rec.Code, rec.Body.String())
	}
}

func TestCORSPreflight(t *testing.T) {
	core, logs := observer.New(zap.InfoLevel)
	env := newTestEnv(t, 60, nil, zap.New(core))

	req := httptest.NewRequest(http.MethodOptions, "/api-keys", nil)
	req.Header.Set("Origin", "https://agent.example")
	req.Header.Set("Access-Control-Request-Method", "DELETE")
	req.Header.Set("Access-Control-Request-Headers", "authorization,content-type")
	rec := httptest.NewRecorder()
	env.engine.ServeHTTP(rec, req)

	h := rec.Result().Header
	if rec.Code != http.StatusNoContent || rec.Body.Len() != 0 || len(env.redis.Keys()) != 0 {
		t.Fatalf("unexpected preflight response: %d %s keys=%v", rec.Code, rec.Body, env.redis.Keys())
	}
	if h.Get("Access-Control-Allow-Origin") != "*" || h.Get("Access-Control-Allow-Credentials") != "" {
		t.Fatalf("unexpected origin policy: %v", h)
	}
	methods := strings.Split(h.Get("Access-Control-Allow-Methods"), ",")
	if !strings.Contains(strings.Join(methods, ","), "DELETE") || !strings.Contains(strings.Join(methods, ","), "POST") {
		t.Fatalf("DELETE/POST not allowed: %v", methods)
	}
	allowed := strings.ToLower(h.Get("Access-Control-Allow-Headers"))
	for _, name := range []string{"authorization", "content-type"} {
		if !strings.Contains(allowed, name) {
			t.Errorf("missing %s in allowed headers: %v", name, allowed)
		}
	}
	entries := logs.FilterMessage("http request").All()
	id := h.Get("X-Request-ID")
	if id == "" || len(entries) != 1 || entries[0].ContextMap()["request_id"] != id || entries[0].ContextMap()["status"] != int64(rec.Code) {
		t.Fatalf("unexpected preflight access log: %v", entries)
	}
}

func TestCORSActualRequests(t *testing.T) {
	env := newTestEnv(t, 60, nil, zap.NewNop())
	for _, tc := range []struct {
		method, path string
		status       int
	}{
		{"GET", "/health", 200},
		{"GET", "/api-keys", 401},
		{"POST", "/v1/chat/completions", 401},
		{"GET", "/public/api-key", 404},
		{"GET", "/missing", 404},
	} {
		t.Run(tc.method+" "+tc.path, func(t *testing.T) {
			req := httptest.NewRequest(tc.method, tc.path, nil)
			req.Header.Set("Origin", "https://agent.example")
			rec := httptest.NewRecorder()
			env.engine.ServeHTTP(rec, req)
			h := rec.Result().Header
			if rec.Code != tc.status || h.Get("Access-Control-Allow-Origin") != "*" ||
				!strings.EqualFold(h.Get("Access-Control-Expose-Headers"), "X-Request-ID,Retry-After,X-Run-ID,X-Call-ID") {
				t.Fatalf("unexpected cross-origin response: %d %v %s", rec.Code, h, rec.Body.String())
			}
		})
	}
}

func newProxyEnv(t *testing.T, baseURL string, limit int, log *zap.Logger) *testEnv {
	t.Helper()
	proxies, err := proxy.NewHandlers(map[string]config.Provider{
		"test": {BaseURL: baseURL, APIKey: "upstream-secret"},
	}, log)
	if err != nil {
		t.Fatal(err)
	}
	env := newTestEnv(t, limit, proxies, log)
	return env
}

func TestForwarding(t *testing.T) {
	const payload = `{"model":"test-model","messages":[{"role":"user","content":"hello"}]}`
	for _, status := range []int{200, 429, 500} {
		t.Run(http.StatusText(status), func(t *testing.T) {
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				body, err := io.ReadAll(r.Body)
				if err != nil {
					t.Error(err)
				}
				if r.Method != "POST" || r.URL.Path != "/handler/v1/chat/completions" || r.URL.RawQuery != "tag=a&tag=b&value=x%2By" {
					t.Errorf("unexpected upstream request: %s %s", r.Method, r.URL)
				}
				var forwarded map[string]json.RawMessage
				if err := json.Unmarshal(body, &forwarded); err != nil {
					t.Errorf("request body is not JSON: %s", body)
				} else if string(forwarded["model"]) != `"test-model"` || string(forwarded["max_tokens"]) != "4096" {
					t.Errorf("unexpected forwarded request body: %s", body)
				}
				if r.Header.Get("Authorization") != "Bearer upstream-secret" {
					t.Error("upstream authorization was not replaced")
				}
				for _, name := range []string{"X-Provider", "X-Run-ID", "X-Call-ID", "Cookie", "X-Api-Key", "Proxy-Authorization", "X-Forwarded-For"} {
					if r.Header.Get(name) != "" {
						t.Errorf("client header leaked: %s", name)
					}
				}
				if r.Header.Get("Content-Type") != "application/json" || r.Header.Get("Accept") != "application/json, text/event-stream" {
					t.Errorf("unexpected upstream content headers: %v", r.Header)
				}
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

			core, logs := observer.New(zap.DebugLevel)
			env := newProxyEnv(t, upstream.URL+"/handler/v1/", 60, zap.New(core))
			apiKey, keyID := env.createKey(userAlice, "forward", 0)

			req := httptest.NewRequestWithContext(t.Context(), "POST", "/v1/chat/completions?tag=a&tag=b&value=x%2By", strings.NewReader(payload))
			req.Header.Set("Origin", "https://agent.example")
			for _, name := range []string{"Cookie", "X-Api-Key", "Proxy-Authorization", "X-Forwarded-For"} {
				req.Header.Set(name, "client-secret")
			}
			req.Header.Set("Authorization", "Bearer "+apiKey)
			req.Header.Set("X-Run-ID", "echo-run")
			req.Header.Set("X-Call-ID", "echo-call")
			rec := httptest.NewRecorder()
			env.engine.ServeHTTP(rec, req)
			if rec.Code != status || rec.Header().Get("X-Upstream") != "preserved" {
				t.Fatalf("upstream response changed: %d %v %s; logs: %v", rec.Code, rec.Header(), rec.Body.String(), logs.All())
			}
			if rec.Header().Get("X-Run-ID") != "echo-run" || rec.Header().Get("X-Call-ID") != "echo-call" {
				t.Fatalf("call headers were not echoed: %v", rec.Header())
			}
			var responseBody map[string]json.RawMessage
			if err := json.Unmarshal(rec.Body.Bytes(), &responseBody); err != nil || string(responseBody["result"]) != `"unchanged"` {
				t.Fatalf("upstream response body changed: %d %s", rec.Code, rec.Body.String())
			}
			if status == http.StatusOK {
				if _, ok := responseBody["usage"]; !ok {
					t.Fatalf("missing estimated usage in success response: %s", rec.Body.String())
				}
			} else if string(responseBody["result"]) != `"unchanged"` || len(responseBody) != 1 {
				t.Fatalf("error response body changed: %s", rec.Body.String())
			}
			h := rec.Result().Header
			if h.Get("Access-Control-Allow-Origin") != "*" || h.Get("Access-Control-Allow-Credentials") != "" || len(h.Values("Access-Control-Expose-Headers")) != 1 {
				t.Fatalf("upstream CORS headers leaked: %v", h)
			}
			entries := logs.FilterMessage("http request").All()
			if len(entries) != 1 || entries[0].ContextMap()["status"] != int64(status) {
				t.Fatalf("missing access log: %v", entries)
			}
			id := rec.Header().Get("X-Request-ID")
			if id == "" || id == "upstream-id" || len(rec.Header().Values("X-Request-ID")) != 1 {
				t.Fatalf("invalid gateway request ID: %v", rec.Header().Values("X-Request-ID"))
			}
			fields := entries[0].ContextMap()
			if fields["provider"] != "test" || fields["response_interrupted"] != false || fields["user_id"] != userAlice || fields["api_key_id"] != keyID {
				t.Fatalf("unexpected access fields: %v", fields)
			}
			if fields["request_id"] != id {
				t.Fatalf("access request ID differs from response: %v", fields)
			}
			for _, entry := range logs.FilterMessage("model request").All() {
				if entry.ContextMap()["request_id"] != id {
					t.Fatalf("model request ID differs: %v", entry.ContextMap())
				}
			}
		})
	}
}

func TestUpstreamConnectionFailure(t *testing.T) {
	upstream := httptest.NewServer(http.NotFoundHandler())
	upstream.Close()
	core, logs := observer.New(zap.DebugLevel)
	env := newProxyEnv(t, upstream.URL, 60, zap.New(core))
	apiKey, _ := env.createKey(userAlice, "proxy-error", 0)

	req := httptest.NewRequestWithContext(t.Context(), "POST", "/v1/chat/completions", strings.NewReader(`{"model":"test-model","messages":[{"role":"user","content":"hi"}]}`))
	req.Header.Set("Authorization", "Bearer "+apiKey)
	rec := httptest.NewRecorder()
	env.engine.ServeHTTP(rec, req)

	const want = `{"error":{"message":"upstream request failed","type":"upstream_error"}}`
	if rec.Code != http.StatusBadGateway || rec.Body.String() != want {
		t.Fatalf("unexpected gateway error: %d %s", rec.Code, rec.Body.String())
	}
	entries := logs.FilterMessage("upstream request failed").All()
	if len(entries) != 1 || entries[0].Level != zap.ErrorLevel || entries[0].ContextMap()["provider"] != "test" {
		t.Fatalf("missing upstream error log: %v", entries)
	}
	if id := rec.Header().Get("X-Request-ID"); id == "" || entries[0].ContextMap()["request_id"] != id {
		t.Fatalf("upstream error log missing request ID %q: %v", id, entries)
	}
}

func TestSSEFlushesBeforeUpstreamCompletes(t *testing.T) {
	const first = "event: token\nid: 1\ndata: {\"text\":\"hello\"}\n\n"
	const last = "data: [DONE]\n\n"
	release := make(chan struct{})
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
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
	env := newProxyEnv(t, upstream.URL+"/v1", 60, zap.NewNop())
	apiKey, _ := env.createKey(userAlice, "sse", 0)
	gateway := httptest.NewServer(env.engine)
	t.Cleanup(gateway.Close)
	t.Cleanup(cancel)

	req, err := http.NewRequestWithContext(ctx, "POST", gateway.URL+"/v1/chat/completions", strings.NewReader(`{"model":"test-model","stream":true,"messages":[{"role":"user","content":"hi"}]}`))
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Authorization", "Bearer "+apiKey)
	resp, err := gateway.Client().Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK || resp.Header.Get("X-Accel-Buffering") != "no" {
		body, _ := io.ReadAll(resp.Body)
		t.Fatalf("unexpected SSE response: %d %v %s", resp.StatusCode, resp.Header, body)
	}
	buf := make([]byte, len(first))
	if _, err := io.ReadFull(resp.Body, buf); err != nil {
		t.Fatalf("first event buffered: %v", err)
	}
	if string(buf) != first {
		t.Fatalf("SSE event changed: %q", buf)
	}
	close(release)
	rest, err := io.ReadAll(resp.Body)
	if err != nil || !strings.HasSuffix(string(rest), last) || strings.Contains(string(rest), `"usage_source"`) {
		t.Fatalf("SSE ending was changed or usage was injected: %q, %v", rest, err)
	}
}

func TestClientDisconnectCancelsUpstream(t *testing.T) {
	canceled := make(chan struct{})
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = io.WriteString(w, "data: ready\n\n")
		w.(http.Flusher).Flush()
		<-r.Context().Done()
		close(canceled)
	}))
	t.Cleanup(upstream.Close)
	env := newProxyEnv(t, upstream.URL, 60, zap.NewNop())
	apiKey, _ := env.createKey(userAlice, "disconnect", 0)
	gateway := httptest.NewServer(env.engine)
	t.Cleanup(gateway.Close)
	t.Cleanup(cancel)

	req, err := http.NewRequestWithContext(ctx, "POST", gateway.URL+"/v1/chat/completions", strings.NewReader(`{"model":"test-model","stream":true,"messages":[{"role":"user","content":"hi"}]}`))
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Authorization", "Bearer "+apiKey)
	resp, err := gateway.Client().Do(req)
	if err != nil {
		t.Fatal(err)
	}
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
	_ = resp.Body.Close()
	select {
	case <-canceled:
	case <-ctx.Done():
		t.Fatal("client disconnect did not cancel upstream")
	}
}

func TestRecovery(t *testing.T) {
	for _, written := range []bool{false, true} {
		name := "before response"
		if written {
			name = "after response"
		}
		t.Run(name, func(t *testing.T) {
			core, logs := observer.New(zap.DebugLevel)
			env := newTestEnv(t, 60, nil, zap.New(core))
			env.engine.GET("/panic", func(c *gin.Context) {
				if written {
					c.String(200, "partial")
				}
				panic("test panic")
			})
			rec := httptest.NewRecorder()
			req := httptest.NewRequest(http.MethodGet, "/panic", nil)
			req.Header.Set("Origin", "https://agent.example")
			env.engine.ServeHTTP(rec, req)
			if rec.Result().Header.Get("Access-Control-Allow-Origin") != "*" {
				t.Fatal("missing CORS header after panic")
			}
			if written {
				if rec.Code != 200 || rec.Body.String() != "partial" {
					t.Fatalf("recovery appended to written response: %d %s", rec.Code, rec.Body.String())
				}
			} else if rec.Code != 500 || rec.Body.String() != `{"code":500,"message":"internal server error","data":null}` {
				t.Fatalf("unexpected panic response: %d %s", rec.Code, rec.Body.String())
			}
			entries := logs.FilterMessage("panic recovered").All()
			if len(entries) != 1 || entries[0].Level != zap.ErrorLevel {
				t.Fatalf("missing panic log: %v", entries)
			}
			id := rec.Header().Get("X-Request-ID")
			access := logs.FilterMessage("http request").All()
			if id == "" || len(access) != 1 || entries[0].ContextMap()["request_id"] != id || access[0].ContextMap()["request_id"] != id {
				t.Fatalf("logs must share request ID %q: %v", id, logs.All())
			}
			if access[0].ContextMap()["response_interrupted"] != written {
				t.Fatalf("unexpected access log: %v", access[0].ContextMap())
			}
		})
	}
}

func TestRecoveryUsesRouteErrorFormat(t *testing.T) {
	env := newTestEnv(t, 60, nil, zap.NewNop())
	env.engine.GET("/panic-openai", response.UseOpenAIErrors, func(*gin.Context) {
		panic("test panic")
	})
	rec := httptest.NewRecorder()
	env.engine.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/panic-openai", nil))
	const want = `{"error":{"message":"internal server error","type":"internal_error"}}`
	if rec.Code != http.StatusInternalServerError || rec.Body.String() != want {
		t.Fatalf("got %d %s, want 500 %s", rec.Code, rec.Body.String(), want)
	}
}

func TestRequestLifecyclePreservesAbortHandler(t *testing.T) {
	core, logs := observer.New(zap.DebugLevel)
	env := newTestEnv(t, 60, nil, zap.New(core))
	env.engine.GET("/abort", func(*gin.Context) {
		panic(http.ErrAbortHandler)
	})

	rec := httptest.NewRecorder()
	recovered := func() (recovered any) {
		defer func() {
			recovered = recover()
		}()
		env.engine.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/abort", nil))
		return nil
	}()
	if recovered != http.ErrAbortHandler {
		t.Fatalf("panic = %v, want http.ErrAbortHandler", recovered)
	}
	if rec.Body.Len() != 0 {
		t.Fatalf("abort handler wrote response body: %q", rec.Body.String())
	}
	access := logs.FilterMessage("http request").All()
	if len(access) != 1 || access[0].ContextMap()["response_interrupted"] != true {
		t.Fatalf("unexpected access log: %v", logs.All())
	}
	if entries := logs.FilterMessage("panic recovered").All(); len(entries) != 0 {
		t.Fatalf("abort handler must not be logged as a recovered panic: %v", entries)
	}
}

func itoa(id int64) string {
	return strconv.FormatInt(id, 10)
}
