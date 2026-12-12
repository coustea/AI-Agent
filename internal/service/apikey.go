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
	// ErrAPIKeySecretRequired 表示生成 API Key 时缺少非空密钥材料。
	ErrAPIKeySecretRequired = errors.New("api key secret is required")
	// ErrInvalidExpiration 表示传入的过期时间为负数。
	ErrInvalidExpiration = errors.New("invalid expiration")
	// ErrAPIKeyUnavailable 表示当前没有可领取的有效 Key，需由管理员签发。
	ErrAPIKeyUnavailable = errors.New("api key is not available")
)

// APIKeyService 组合 Redis 客户端与日志器，负责 API Key 的生成和解析校验。
type APIKeyService struct {
	rdb *redis.Client
	log *zap.Logger
}

// NewAPIKeyService 创建 API Key 服务；缺少 Redis 客户端时在启动期返回错误。
func NewAPIKeyService(rdb *redis.Client, baseLog *zap.Logger) (*APIKeyService, error) {
	if rdb == nil {
		return nil, errors.New("redis client is required")
	}
	return &APIKeyService{
		rdb: rdb,
		log: logger.Default(baseLog).With(zap.String("service", "api_key")),
	}, nil
}

// GenerateAPIKey 基于业务密钥与随机熵生成明文 API Key，并替换当前生效的 Key。
func (a *APIKeyService) GenerateAPIKey(ctx context.Context, key string, expiration time.Duration) (string, error) {
	reqID := logger.RequestIDField(ctx)

	if key == "" {
		a.log.Warn("generate api key rejected: empty secret", reqID)
		return "", ErrAPIKeySecretRequired
	}
	if expiration < 0 {
		a.log.Warn("generate api key rejected: invalid expiration", reqID, zap.Duration("expiration", expiration))
		return "", ErrInvalidExpiration
	}

	// 1. 生成随机字节
	data := make([]byte, 32)
	if _, err := rand.Read(data); err != nil {
		a.log.Error("generate api key random bytes failed", reqID, zap.Error(err))
		return "", fmt.Errorf("generate random bytes: %w", err)
	}

	// 2. 混合传入的 key 和随机字节
	hash := sha256.New()
	hash.Write([]byte(key))
	hash.Write(data)

	// 3. 生成明文 API Key
	apiKey := apiKeyPrefix + base64.RawURLEncoding.EncodeToString(hash.Sum(nil))

	// 保存原文供公共领取接口读取；原子覆盖旧 Key，并设置本次有效期。
	if err := a.rdb.Set(ctx, apiKeyRedisKey, apiKey, expiration).Err(); err != nil {
		a.log.Error("save api key to redis failed", reqID, zap.Duration("expiration", expiration), zap.Error(err))
		return "", fmt.Errorf("save api key: %w", err)
	}

	a.log.Info("api key generated", reqID, zap.Duration("expiration", expiration))

	// 返回明文 Key，日志中不输出凭据。
	return apiKey, nil
}

// GetAPIKey 只读取当前共享 Key，不签发、不轮换，也不刷新有效期。
func (a *APIKeyService) GetAPIKey(ctx context.Context) (string, error) {
	reqID := logger.RequestIDField(ctx)
	key, err := a.rdb.Get(ctx, apiKeyRedisKey).Result()
	if err != nil {
		if errors.Is(err, redis.Nil) {
			a.log.Debug("api key not found or expired", reqID)
			return "", ErrAPIKeyUnavailable
		}
		// Redis 自身异常：记录错误并返回 err
		a.log.Error("query api key from redis failed", reqID, zap.Error(err))
		return "", fmt.Errorf("query api key: %w", err)
	}
	// 旧版哈希不能还原成 Key，与缺失数据一样等待管理员重新签发。
	if len(key) != len(apiKeyPrefix)+base64.RawURLEncoding.EncodedLen(sha256.Size) || !strings.HasPrefix(key, apiKeyPrefix) {
		return "", ErrAPIKeyUnavailable
	}
	return key, nil
}

// ParseAPIKey 使用同一份当前 Key 校验请求，轮换后旧 Key 立即失效。
func (a *APIKeyService) ParseAPIKey(ctx context.Context, key string) (bool, error) {
	if !strings.HasPrefix(key, apiKeyPrefix) {
		return false, nil
	}
	current, err := a.GetAPIKey(ctx)
	if errors.Is(err, ErrAPIKeyUnavailable) {
		return false, nil
	}
	if err != nil {
		return false, err
	}
	return subtle.ConstantTimeCompare([]byte(current), []byte(key)) == 1, nil
}

// Delete 删除当前系统保存的 API Key，返回是否实际删除了旧 Key。
func (a *APIKeyService) Delete(ctx context.Context) (bool, error) {
	reqID := logger.RequestIDField(ctx)

	deleted, err := a.rdb.Del(ctx, apiKeyRedisKey).Result()
	if err != nil {
		a.log.Error("delete api key from redis failed", reqID, zap.Error(err))
		return false, fmt.Errorf("delete api key: %w", err)
	}
	if deleted > 0 {
		a.log.Info("old api key deleted", reqID)
		return true, nil
	}
	return false, nil
}
