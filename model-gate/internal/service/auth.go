// auth.go 验证 Mentorly 签发的 JWT 并加载可信用户身份。
package service

import (
	"context"
	"errors"
	"fmt"
	"strings"

	"github.com/coustea/ModelGate/internal/database"
	"github.com/golang-jwt/jwt/v5"
	"gorm.io/gorm"
)

var (
	ErrInvalidToken         = errors.New("invalid token")
	ErrUserDisabled         = errors.New("user disabled")
	ErrInvalidAPIKey        = errors.New("invalid api key")
	ErrAPIKeyNotFound       = errors.New("api key not found")
	ErrInvalidAPIKeyName    = errors.New("invalid api key name")
	ErrInvalidAPIKeyExpires = errors.New("invalid api key expiration")
)

// Identity 是认证后写入请求上下文的可信身份。
type Identity struct {
	UserID   string
	Username string
	APIKeyID int64
}

type mentorlyClaims struct {
	Username string `json:"username"`
	Email    string `json:"email"`
	jwt.RegisteredClaims
}

// AuthService 只验证 JWT 签名并查询用户状态，不负责签发 Token。
type AuthService struct {
	db     *gorm.DB
	secret []byte
}

func NewAuthService(db *gorm.DB, secret string) (*AuthService, error) {
	if db == nil {
		return nil, errors.New("database is required")
	}
	if len(secret) < 32 {
		return nil, errors.New("jwt secret must be at least 32 bytes")
	}
	return &AuthService{db: db, secret: []byte(secret)}, nil
}

// VerifyJWT 按 Mentorly 契约校验 HS256 Token：要求 exp，用户 UUID 取自 sub。
func (a *AuthService) VerifyJWT(ctx context.Context, token string) (Identity, error) {
	claims := &mentorlyClaims{}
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

	userID := strings.TrimSpace(claims.Subject)
	if userID == "" {
		return Identity{}, ErrInvalidToken
	}

	var user database.User
	err = a.db.WithContext(ctx).
		Select("id", "username", "status").
		First(&user, "id = ?", userID).Error
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return Identity{}, ErrInvalidToken
	}
	if err != nil {
		return Identity{}, fmt.Errorf("query user: %w", err)
	}
	if user.Status != database.UserStatusActive {
		return Identity{}, ErrUserDisabled
	}
	return Identity{UserID: user.ID, Username: user.Username}, nil
}
