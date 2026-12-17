// auth.go 无状态验证外部身份系统签发的 HS256 JWT，不访问任何数据库。
package service

import (
	"errors"
	"strings"

	"github.com/coustea/ModelGate/internal/config"
	"github.com/golang-jwt/jwt/v5"
)

var (
	ErrInvalidToken         = errors.New("invalid token")
	ErrInvalidAPIKey        = errors.New("invalid api key")
	ErrAPIKeyNotFound       = errors.New("api key not found")
	ErrInvalidAPIKeyName    = errors.New("invalid api key name")
	ErrInvalidAPIKeyExpires = errors.New("invalid api key expiration")
)

// Identity 是认证后写入请求上下文的可信身份；API Key 鉴权时 Username 为空。
type Identity struct {
	UserID   string
	Username string
	APIKeyID int64
}

// jwtClaims 只读取网关需要的标准声明与可选展示字段，其余声明一律忽略。
type jwtClaims struct {
	Username string `json:"username"`
	Email    string `json:"email"`
	jwt.RegisteredClaims
}

// AuthService 只验证 JWT 签名与标准声明，不负责签发 Token，也不查询用户状态。
type AuthService struct {
	secret []byte
}

// NewAuthService 校验签名密钥不是短密钥或示例模板并构造无状态验签服务。
func NewAuthService(secret string) (*AuthService, error) {
	secret = strings.TrimSpace(secret)
	if err := config.ValidateJWTSecret(secret); err != nil {
		return nil, err
	}
	return &AuthService{secret: []byte(secret)}, nil
}

// VerifyJWT 校验 HS256 签名、必需且未过期的 exp 与非空 sub，返回用户标识；不访问数据库。
func (a *AuthService) VerifyJWT(token string) (Identity, error) {
	claims := &jwtClaims{}
	parsed, err := jwt.ParseWithClaims(
		token,
		claims,
		func(t *jwt.Token) (any, error) {
			if t.Method.Alg() != jwt.SigningMethodHS256.Alg() {
				return nil, ErrInvalidToken
			}
			return a.secret, nil
		},
		jwt.WithValidMethods([]string{jwt.SigningMethodHS256.Alg()}),
		jwt.WithExpirationRequired(),
	)
	if err != nil || !parsed.Valid {
		return Identity{}, ErrInvalidToken
	}

	// sub 是跨系统唯一可信的用户标识，缺失或空白时拒绝而不是回退到其它声明。
	userID := strings.TrimSpace(claims.Subject)
	if userID == "" {
		return Identity{}, ErrInvalidToken
	}
	return Identity{UserID: userID, Username: strings.TrimSpace(claims.Username)}, nil
}
