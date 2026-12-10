// apikey.go 负责生成、哈希存储与校验网关 API Key。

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

	// 4. 计算 API Key 哈希，Redis 中仅保存哈希值，不存明文
	keyHash := apiKeyHash(apiKey)

	// 5. 直接覆盖 Redis 中的旧哈希，同时设定新 Key 的有效期
	if err := a.rdb.Set(ctx, apiKeyRedisKey, keyHash, expiration).Err(); err != nil {
		a.log.Error("save api key to redis failed", reqID, zap.Duration("expiration", expiration), zap.Error(err))
		return "", fmt.Errorf("save api key: %w", err)
	}

	a.log.Info("api key generated", reqID, zap.Duration("expiration", expiration))

	// 6. 返回明文 apiKey 给调用方（日志中不输出明文密钥）
	return apiKey, nil
}

// ParseAPIKey 校验客户端提供的 API Key 是否与当前 Redis 中的哈希一致。
func (a *APIKeyService) ParseAPIKey(ctx context.Context, key string) (bool, error) {
	if key == "" || !strings.HasPrefix(key, apiKeyPrefix) {
		return false, nil
	}

	reqID := logger.RequestIDField(ctx)

	// 1. 查询 Redis 中当前生效的 API Key 哈希
	storedHash, err := a.rdb.Get(ctx, apiKeyRedisKey).Result()
	if err != nil {
		if errors.Is(err, redis.Nil) {
			// Key 不存在或已过期：返回 false，不算系统错误
			a.log.Debug("api key not found or expired", reqID)
			return false, nil
		}
		// Redis 自身异常：记录错误并返回 err
		a.log.Error("query api key from redis failed", reqID, zap.Error(err))
		return false, fmt.Errorf("query api key: %w", err)
	}

	// 2. 计算传入 Key 的哈希并用常量时间比对
	gotHash := apiKeyHash(key)
	return subtle.ConstantTimeCompare([]byte(storedHash), []byte(gotHash)) == 1, nil
}

// apiKeyHash 统一签发存储与认证查询使用的 SHA-256 编码，不保存明文 Key。
func apiKeyHash(key string) string {
	sum := sha256.Sum256([]byte(key))
	return base64.RawURLEncoding.EncodeToString(sum[:])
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
