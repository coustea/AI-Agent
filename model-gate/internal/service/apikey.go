// apikey.go 管理用户级 API Key 的创建、查询、撤销与校验，明文不落库。
package service

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"errors"
	"fmt"
	"math"
	"strings"
	"time"
	"unicode/utf8"

	"github.com/coustea/ModelGate/internal/database"
	"github.com/coustea/ModelGate/internal/logger"
	"go.uber.org/zap"
	"gorm.io/gorm"
)

const (
	apiKeyPrefix          = "mg_"
	apiKeyRandomBytes     = 32
	apiKeyPrefixRandomLen = 8
	maxAPIKeyNameRunes    = 100
	maxExpirationSeconds  = math.MaxInt64 / int64(time.Second)
)

// APIKeyService 以 MySQL 为 API Key 的唯一持久化数据源。
type APIKeyService struct {
	db  *gorm.DB
	log *zap.Logger
}

func NewAPIKeyService(db *gorm.DB, baseLog *zap.Logger) (*APIKeyService, error) {
	if db == nil {
		return nil, errors.New("database is required")
	}
	return &APIKeyService{
		db:  db,
		log: logger.Default(baseLog).With(zap.String("service", "api_key")),
	}, nil
}

// Create 生成随机 API Key，数据库只保存 SHA-256 摘要，明文仅通过返回值交付一次。
func (s *APIKeyService) Create(ctx context.Context, userID, name string, expiresIn int64) (string, *database.APIKey, error) {
	name = strings.TrimSpace(name)
	if name == "" || utf8.RuneCountInString(name) > maxAPIKeyNameRunes {
		return "", nil, ErrInvalidAPIKeyName
	}
	if expiresIn < 0 || expiresIn > maxExpirationSeconds {
		return "", nil, ErrInvalidAPIKeyExpires
	}

	raw := make([]byte, apiKeyRandomBytes)
	if _, err := rand.Read(raw); err != nil {
		return "", nil, fmt.Errorf("generate random bytes: %w", err)
	}
	plain := apiKeyPrefix + base64.RawURLEncoding.EncodeToString(raw)
	digest := sha256.Sum256([]byte(plain))
	now := time.Now().UTC()

	record := &database.APIKey{
		UserID:    userID,
		Name:      name,
		KeyPrefix: plain[:len(apiKeyPrefix)+apiKeyPrefixRandomLen],
		KeyHash:   hex.EncodeToString(digest[:]),
		Status:    database.APIKeyStatusActive,
		CreatedAt: now,
	}
	if expiresIn > 0 {
		expiresAt := now.Add(time.Duration(expiresIn) * time.Second)
		record.ExpiresAt = &expiresAt
	}

	if err := s.db.WithContext(ctx).Create(record).Error; err != nil {
		return "", nil, fmt.Errorf("create api key: %w", err)
	}
	s.log.Info("api key created",
		logger.RequestIDField(ctx),
		zap.String("user_id", userID),
		zap.Int64("api_key_id", record.ID),
		zap.String("key_prefix", record.KeyPrefix),
	)
	return plain, record, nil
}

func (s *APIKeyService) List(ctx context.Context, userID string) ([]database.APIKey, error) {
	var keys []database.APIKey
	err := s.db.WithContext(ctx).
		Where("user_id = ?", userID).
		Order("id DESC").
		Find(&keys).Error
	if err != nil {
		return nil, fmt.Errorf("list api keys: %w", err)
	}
	return keys, nil
}

func (s *APIKeyService) Get(ctx context.Context, userID string, id int64) (*database.APIKey, error) {
	var key database.APIKey
	err := s.db.WithContext(ctx).
		Where("id = ? AND user_id = ?", id, userID).
		First(&key).Error
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return nil, ErrAPIKeyNotFound
	}
	if err != nil {
		return nil, fmt.Errorf("get api key: %w", err)
	}
	return &key, nil
}

// Revoke 将归属当前用户的 Key 标记为已撤销，重复撤销保持幂等。
func (s *APIKeyService) Revoke(ctx context.Context, userID string, id int64) error {
	result := s.db.WithContext(ctx).
		Model(&database.APIKey{}).
		Where("id = ? AND user_id = ?", id, userID).
		Update("status", database.APIKeyStatusRevoked)
	if result.Error != nil {
		return fmt.Errorf("revoke api key: %w", result.Error)
	}
	if result.RowsAffected > 0 {
		s.log.Info("api key revoked",
			logger.RequestIDField(ctx),
			zap.String("user_id", userID),
			zap.Int64("api_key_id", id),
		)
		return nil
	}

	var count int64
	if err := s.db.WithContext(ctx).
		Model(&database.APIKey{}).
		Where("id = ? AND user_id = ?", id, userID).
		Count(&count).Error; err != nil {
		return fmt.Errorf("check api key ownership: %w", err)
	}
	if count == 0 {
		return ErrAPIKeyNotFound
	}
	return nil
}

// Validate 校验 API Key 格式、状态、有效期和归属用户状态。
func (s *APIKeyService) Validate(ctx context.Context, plainKey string) (Identity, error) {
	if !strings.HasPrefix(plainKey, apiKeyPrefix) ||
		len(plainKey) != len(apiKeyPrefix)+base64.RawURLEncoding.EncodedLen(apiKeyRandomBytes) {
		return Identity{}, ErrInvalidAPIKey
	}
	digest := sha256.Sum256([]byte(plainKey))

	var key database.APIKey
	err := s.db.WithContext(ctx).
		Where("key_hash = ? AND status = ?", hex.EncodeToString(digest[:]), database.APIKeyStatusActive).
		First(&key).Error
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return Identity{}, ErrInvalidAPIKey
	}
	if err != nil {
		return Identity{}, fmt.Errorf("query api key: %w", err)
	}
	if key.ExpiresAt != nil && !key.ExpiresAt.After(time.Now().UTC()) {
		return Identity{}, ErrInvalidAPIKey
	}

	var user database.User
	err = s.db.WithContext(ctx).
		Select("id", "username", "status").
		First(&user, "id = ?", key.UserID).Error
	if errors.Is(err, gorm.ErrRecordNotFound) {
		return Identity{}, ErrInvalidAPIKey
	}
	if err != nil {
		return Identity{}, fmt.Errorf("query user: %w", err)
	}
	if user.Status != database.UserStatusActive {
		return Identity{}, ErrInvalidAPIKey
	}
	return Identity{UserID: user.ID, Username: user.Username, APIKeyID: key.ID}, nil
}
