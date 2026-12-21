// auth_test.go 覆盖 service.AuthService 校验外部 HS256 JWT 的契约：
// 合法令牌返回可信用户身份，签名、有效期、声明、算法和格式异常统一映射为 ErrInvalidToken。
package service_test

import (
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"errors"
	"testing"
	"time"

	"github.com/coustea/ModelGate/internal/service"
)

// testJWTSecret 是仅用于本文件签发和验证 JWT 的固定测试密钥，避免依赖运行时配置。
const testJWTSecret = "service-test-jwt-secret-0123456789abcdef"

// signTestJWT 按 JWT 紧凑序列化格式手工生成 HS256 测试令牌。
// header 与 claims 直接 JSON 编码并作无填充 Base64URL 编码，secret 决定签名；
// 不做合法性校验，便于构造不支持算法、缺失声明或格式异常的拒绝用例。
func signTestJWT(t *testing.T, secret string, header, claims map[string]any) string {
	t.Helper()
	// 逐段 JSON 序列化并去掉 Base64URL 填充，匹配 JWT 紧凑格式要求。
	encode := func(value map[string]any) string {
		raw, err := json.Marshal(value)
		if err != nil {
			t.Fatal(err)
		}
		return base64.RawURLEncoding.EncodeToString(raw)
	}
	// 按 header.claims 组装待签名输入，HMAC 只覆盖此前两段内容。
	signingInput := encode(header) + "." + encode(claims)
	// 用测试密钥计算 HMAC-SHA256，生成第三段签名。
	mac := hmac.New(sha256.New, []byte(secret))
	_, _ = mac.Write([]byte(signingInput))
	// 对签名作无填充 Base64URL 编码后拼成三段式令牌。
	return signingInput + "." + base64.RawURLEncoding.EncodeToString(mac.Sum(nil))
}

// TestAuthServiceVerifiesJWT 验证合法 HS256 JWT 解析为启用用户身份且 APIKeyID 为零，
// 签名错误、过期、声明缺失或非法、算法不支持及结构畸形均返回 ErrInvalidToken。
func TestAuthServiceVerifiesJWT(t *testing.T) {
	// 注入对 user-1 返回启用的账号查询替身，使合法令牌通过启用状态检查。
	auth := service.NewAuthService(testJWTSecret, func(_ context.Context, id string) (bool, error) { return id == "user-1", nil })
	// 标准 HS256 头作为签发基线，异常用例只替换签名、声明或头字段。
	header := map[string]any{"alg": "HS256", "typ": "JWT"}
	// 以真实测试密钥和未来过期时间签发合法令牌，建立正向解析基线。
	valid := signTestJWT(t, testJWTSecret, header, map[string]any{
		"sub": "user-1", "exp": time.Now().Add(time.Hour).Unix(),
	})
	identity, err := auth.VerifyJWT(t.Context(), valid)
	// 合法令牌应返回 sub 对应 UserID，且 APIKeyID 保持 0 表示不是 API Key 身份。
	if err != nil || identity.UserID != "user-1" || identity.APIKeyID != 0 {
		t.Fatalf("valid token rejected: %+v, %v", identity, err)
	}

	// 表驱动覆盖签名、时间窗口、必填声明、算法白名单与紧凑格式解析等令牌解析拒绝分支。
	cases := []struct {
		name  string
		token string
	}{
		// 使用另一密钥签名，header 与 claims 合法但 HMAC 校验必须失败。
		{"wrong signature", signTestJWT(t, "another-secret-0123456789abcdef001", header, map[string]any{"sub": "user-1", "exp": time.Now().Add(time.Hour).Unix()})},
		// exp 已过去 1 分钟，令牌必须按过期拒绝。
		{"expired", signTestJWT(t, testJWTSecret, header, map[string]any{"sub": "user-1", "exp": time.Now().Add(-time.Minute).Unix()})},
		// 完全缺少 exp，验证 WithExpirationRequired 强制要求过期时间声明。
		{"missing exp", signTestJWT(t, testJWTSecret, header, map[string]any{"sub": "user-1"})},
		// sub 只有空白字符，去空白后为空必须拒绝，避免产生无主体身份。
		{"missing sub", signTestJWT(t, testJWTSecret, header, map[string]any{"sub": "  ", "exp": time.Now().Add(time.Hour).Unix()})},
		// nbf 位于未来 1 分钟，令牌尚未生效必须拒绝。
		{"not-before future", signTestJWT(t, testJWTSecret, header, map[string]any{"sub": "user-1", "exp": time.Now().Add(time.Hour).Unix(), "nbf": time.Now().Add(time.Minute).Unix()})},
		// header 声明 alg=none 但令牌仍带 HS256 签名，验证固定算法白名单拒绝算法混淆。
		{"unsupported alg", signTestJWT(t, testJWTSecret, map[string]any{"alg": "none"}, map[string]any{"sub": "user-1", "exp": time.Now().Add(time.Hour).Unix()})},
		// 单段文本不满足 header.payload.signature 结构，解析阶段应失败。
		{"malformed", "not-a-jwt"},
		// 四段结构违反 JWT 紧凑格式，必须按非法令牌拒绝。
		{"too many parts", "a.b.c.d"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			// 表内每个令牌拒绝用例都返回 ErrInvalidToken，阻止底层签名或解析错误类型外泄。
			if _, err := auth.VerifyJWT(t.Context(), tc.token); !errors.Is(err, service.ErrInvalidToken) {
				t.Fatalf("got %v, want ErrInvalidToken", err)
			}
		})
	}
}
