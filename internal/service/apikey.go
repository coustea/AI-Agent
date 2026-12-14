// apikey.go 负责生成、保存、领取与校验当前共享的网关 API Key。

package service

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/base64"
	"errors"
	"fmt"
	"strings"
	"time"

	"github.com/coustea/ModelGate/internal/logger"
	"github.com/redis/go-redis/v9"
	"go.uber.org/zap"
)

const (
	apiKeyRedisKey = "apikey:current"
	apiKeyPrefix   = "sk-"
)

var (
	// ErrAPIKeySecretRequired 表示初始化时缺少签发密钥材料。
	ErrAPIKeySecretRequired = errors.New("api key secret is required")
	// ErrInvalidExpiration 表示传入的过期时间为负数。
	ErrInvalidExpiration = errors.New("invalid expiration")
	// ErrAPIKeyUnavailable 表示当前没有可领取的有效 Key，需由管理员签发。
	ErrAPIKeyUnavailable = errors.New("api key is not available")
)

// APIKeyService 管理网关共享 Key，签发材料只在初始化时传入。
type APIKeyService struct {
	rdb    *redis.Client
	secret string
	log    *zap.Logger
}

// NewAPIKeyService 在启动时检查 Redis 客户端和签发材料。
func NewAPIKeyService(rdb *redis.Client, secret string, baseLog *zap.Logger) (*APIKeyService, error) {
	if rdb == nil {
		return nil, errors.New("redis client is required")
	}
	if secret == "" {
		return nil, ErrAPIKeySecretRequired
	}
	return &APIKeyService{
		rdb:    rdb,
		secret: secret,
		log:    logger.Default(baseLog).With(zap.String("service", "api_key")),
	}, nil
}

// Generate 使用签发材料和随机字节生成新 Key，替换当前共享 Key。
func (a *APIKeyService) Generate(ctx context.Context, expiration time.Duration) (string, error) {
	reqID := logger.RequestIDField(ctx)
	if expiration < 0 {
		a.log.Warn("generate api key rejected: invalid expiration", reqID, zap.Duration("expiration", expiration))
		return "", ErrInvalidExpiration
	}

	// 每次签发都加入新的随机字节，同一份签发材料也能轮换 Key。
	data := make([]byte, 32)
	if _, err := rand.Read(data); err != nil {
		a.log.Error("generate api key random bytes failed", reqID, zap.Error(err))
		return "", fmt.Errorf("generate random bytes: %w", err)
	}

	hash := sha256.New()
	hash.Write([]byte(a.secret))
	hash.Write(data)
	apiKey := apiKeyPrefix + base64.RawURLEncoding.EncodeToString(hash.Sum(nil))

	// 一次 SET 覆盖旧 Key 和有效期，避免先删除再写入造成认证空窗。
	if err := a.rdb.Set(ctx, apiKeyRedisKey, apiKey, expiration).Err(); err != nil {
		a.log.Error("save api key to redis failed", reqID, zap.Duration("expiration", expiration), zap.Error(err))
		return "", fmt.Errorf("save api key: %w", err)
	}

	a.log.Info("api key generated", reqID, zap.Duration("expiration", expiration))

	return apiKey, nil
}

// Current 只读取当前共享 Key，不刷新有效期。
func (a *APIKeyService) Current(ctx context.Context) (string, error) {
	reqID := logger.RequestIDField(ctx)
	key, err := a.rdb.Get(ctx, apiKeyRedisKey).Result()
	if errors.Is(err, redis.Nil) {
		a.log.Debug("api key not found or expired", reqID)
		return "", ErrAPIKeyUnavailable
	}
	if err != nil {
		a.log.Error("query api key from redis failed", reqID, zap.Error(err))
		return "", fmt.Errorf("query api key: %w", err)
	}
	// 旧版哈希不能还原成 Key，与缺失数据一样等待管理员重新签发。
	if len(key) != len(apiKeyPrefix)+base64.RawURLEncoding.EncodedLen(sha256.Size) || !strings.HasPrefix(key, apiKeyPrefix) {
		return "", ErrAPIKeyUnavailable
	}
	return key, nil
}

// Validate 校验请求凭据，缺失或过期算认证失败，Redis 故障单独返回。
func (a *APIKeyService) Validate(ctx context.Context, key string) (bool, error) {
	if !strings.HasPrefix(key, apiKeyPrefix) {
		return false, nil
	}
	current, err := a.Current(ctx)
	if errors.Is(err, ErrAPIKeyUnavailable) {
		return false, nil
	}
	if err != nil {
		return false, err
	}
	return subtle.ConstantTimeCompare([]byte(current), []byte(key)) == 1, nil
}
