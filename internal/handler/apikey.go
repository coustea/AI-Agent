// apikey.go 处理 API Key 生成 HTTP 请求，负责解析有效期参数、调用服务并统一映射响应。

package handler

import (
	"errors"
	"io"
	"math"
	"net/http"
	"time"

	"github.com/coustea/ModelGate/internal/logger"
	"github.com/coustea/ModelGate/internal/response"
	"github.com/coustea/ModelGate/internal/service"
	"github.com/gin-gonic/gin"
	"go.uber.org/zap"
)

const maxExpirationSeconds = math.MaxInt64 / int64(time.Second)

type generateAPIKeyRequest struct {
	// ExpiresInSeconds 指定 API Key 有效时长（秒）；0 或省略表示永不过期。
	ExpiresInSeconds int64 `json:"expires_in_seconds"`
}

type generateAPIKeyResponse struct {
	APIKey           string     `json:"api_key"`
	ExpiresInSeconds int64      `json:"expires_in_seconds"`
	ExpiresAt        *time.Time `json:"expires_at,omitempty"`
}

// APIKeyHandler 处理网关 API Key 的签发请求。
type APIKeyHandler struct {
	*service.APIKeyService
	secret string
	log    *zap.Logger
}

// NewAPIKeyHandler 创建 API Key 处理器。
func NewAPIKeyHandler(secret string, apiKeys *service.APIKeyService, baseLog *zap.Logger) *APIKeyHandler {
	return &APIKeyHandler{
		APIKeyService: apiKeys,
		secret:        secret,
		log:           logger.Default(baseLog),
	}
}

// Generate 签发新的网关 API Key。支持空请求体（永不过期）或 JSON 传入 expires_in_seconds。
func (a *APIKeyHandler) Generate(c *gin.Context) {
	ctx := c.Request.Context()
	reqID := logger.RequestIDField(ctx)

	var req generateAPIKeyRequest
	if err := c.ShouldBindJSON(&req); err != nil && !errors.Is(err, io.EOF) {
		a.log.Warn(
			"invalid generate api key request",
			reqID,
			zap.String("client_ip", c.ClientIP()),
			zap.Error(err),
		)
		response.Error(c, http.StatusBadRequest, "invalid request body")
		return
	}

	// 先校验秒数范围，再转换为纳秒，避免 time.Duration 溢出。
	if req.ExpiresInSeconds < 0 || req.ExpiresInSeconds > maxExpirationSeconds {
		a.log.Warn(
			"invalid api key expiration",
			reqID,
			zap.Int64("expires_in_seconds", req.ExpiresInSeconds),
			zap.String("client_ip", c.ClientIP()),
		)
		response.Error(c, http.StatusBadRequest, "expires_in_seconds must be a valid non-negative integer")
		return
	}

	expiration := time.Duration(req.ExpiresInSeconds) * time.Second
	apiKey, err := a.GenerateAPIKey(ctx, a.secret, expiration)
	if err != nil {
		a.log.Error(
			"generate api key failed",
			reqID,
			zap.String("client_ip", c.ClientIP()),
			zap.Error(err),
		)
		response.Error(c, http.StatusInternalServerError, "failed to generate api key")
		return
	}

	resp := generateAPIKeyResponse{
		APIKey:           apiKey,
		ExpiresInSeconds: req.ExpiresInSeconds,
	}
	if expiration > 0 {
		expiresAt := time.Now().Add(expiration)
		resp.ExpiresAt = &expiresAt
	}

	response.Success(c, http.StatusCreated, resp)
}
