// apikey.go 处理用户级 API Key 的创建、列表、详情与撤销请求。
package handler

import (
	"errors"
	"net/http"
	"strconv"
	"time"

	"github.com/coustea/ModelGate/internal/database"
	"github.com/coustea/ModelGate/internal/logger"
	"github.com/coustea/ModelGate/internal/middleware"
	"github.com/coustea/ModelGate/internal/response"
	"github.com/coustea/ModelGate/internal/service"
	"github.com/gin-gonic/gin"
	"go.uber.org/zap"
)

type createAPIKeyRequest struct {
	Name      string `json:"name"`
	ExpiresIn *int64 `json:"expires_in"`
}

type apiKeyResponse struct {
	ID        int64      `json:"id"`
	Name      string     `json:"name"`
	KeyPrefix string     `json:"key_prefix"`
	Status    int16      `json:"status"`
	ExpiresAt *time.Time `json:"expires_at"`
	CreatedAt time.Time  `json:"created_at"`
}

type createAPIKeyResponse struct {
	apiKeyResponse
	APIKey string `json:"api_key"`
}

// APIKeyHandler 处理当前 JWT 用户的 API Key 管理请求。
type APIKeyHandler struct {
	keys *service.APIKeyService
	log  *zap.Logger
}

func NewAPIKeyHandler(keys *service.APIKeyService, log *zap.Logger) *APIKeyHandler {
	return &APIKeyHandler{keys: keys, log: logger.Default(log)}
}

func toAPIKeyResponse(key *database.APIKey) apiKeyResponse {
	return apiKeyResponse{
		ID:        key.ID,
		Name:      key.Name,
		KeyPrefix: key.KeyPrefix,
		Status:    key.Status,
		ExpiresAt: key.ExpiresAt,
		CreatedAt: key.CreatedAt,
	}
}

// Create 为当前登录用户创建 API Key，完整明文只在本响应中返回一次。
func (a *APIKeyHandler) Create(c *gin.Context) {
	c.Header("Cache-Control", "no-store")
	ctx := c.Request.Context()
	identity, ok := middleware.Identity(c)
	if !ok {
		response.Error(c, http.StatusUnauthorized, "authentication required")
		return
	}

	var req createAPIKeyRequest
	if err := c.ShouldBindJSON(&req); err != nil {
		response.Error(c, http.StatusBadRequest, "invalid request body")
		return
	}
	if req.ExpiresIn == nil {
		response.Error(c, http.StatusBadRequest, "expires_in is required")
		return
	}

	plain, key, err := a.keys.Create(ctx, identity.UserID, req.Name, *req.ExpiresIn)
	if err != nil {
		switch {
		case errors.Is(err, service.ErrInvalidAPIKeyName):
			response.Error(c, http.StatusBadRequest, "name must be non-empty and at most 100 characters")
		case errors.Is(err, service.ErrInvalidAPIKeyExpires):
			response.Error(c, http.StatusBadRequest, "expires_in must be a valid non-negative integer")
		default:
			a.log.Error("create api key failed",
				logger.RequestIDField(ctx),
				zap.String("user_id", identity.UserID),
				zap.Error(err),
			)
			response.Error(c, http.StatusInternalServerError, "failed to create api key")
		}
		return
	}

	response.Success(c, http.StatusCreated, createAPIKeyResponse{
		apiKeyResponse: toAPIKeyResponse(key),
		APIKey:         plain,
	})
}

// List 返回当前登录用户的全部 API Key 元数据。
func (a *APIKeyHandler) List(c *gin.Context) {
	ctx := c.Request.Context()
	identity, ok := middleware.Identity(c)
	if !ok {
		response.Error(c, http.StatusUnauthorized, "authentication required")
		return
	}

	keys, err := a.keys.List(ctx, identity.UserID)
	if err != nil {
		a.log.Error("list api keys failed",
			logger.RequestIDField(ctx),
			zap.String("user_id", identity.UserID),
			zap.Error(err),
		)
		response.Error(c, http.StatusInternalServerError, "failed to list api keys")
		return
	}

	out := make([]apiKeyResponse, 0, len(keys))
	for i := range keys {
		out = append(out, toAPIKeyResponse(&keys[i]))
	}
	response.Success(c, http.StatusOK, out)
}

// Get 返回当前用户指定 API Key 的元数据，非本人 Key 视为不存在。
func (a *APIKeyHandler) Get(c *gin.Context) {
	ctx := c.Request.Context()
	identity, ok := middleware.Identity(c)
	if !ok {
		response.Error(c, http.StatusUnauthorized, "authentication required")
		return
	}
	id, ok := parseAPIKeyID(c)
	if !ok {
		return
	}

	key, err := a.keys.Get(ctx, identity.UserID, id)
	if err != nil {
		if errors.Is(err, service.ErrAPIKeyNotFound) {
			response.Error(c, http.StatusNotFound, "API key not found")
			return
		}
		a.log.Error("get api key failed",
			logger.RequestIDField(ctx),
			zap.String("user_id", identity.UserID),
			zap.Int64("api_key_id", id),
			zap.Error(err),
		)
		response.Error(c, http.StatusInternalServerError, "failed to get api key")
		return
	}
	response.Success(c, http.StatusOK, toAPIKeyResponse(key))
}

// Delete 撤销当前用户的指定 API Key，记录保留用于审计。
func (a *APIKeyHandler) Delete(c *gin.Context) {
	ctx := c.Request.Context()
	identity, ok := middleware.Identity(c)
	if !ok {
		response.Error(c, http.StatusUnauthorized, "authentication required")
		return
	}
	id, ok := parseAPIKeyID(c)
	if !ok {
		return
	}

	if err := a.keys.Revoke(ctx, identity.UserID, id); err != nil {
		if errors.Is(err, service.ErrAPIKeyNotFound) {
			response.Error(c, http.StatusNotFound, "API key not found")
			return
		}
		a.log.Error("revoke api key failed",
			logger.RequestIDField(ctx),
			zap.String("user_id", identity.UserID),
			zap.Int64("api_key_id", id),
			zap.Error(err),
		)
		response.Error(c, http.StatusInternalServerError, "failed to delete api key")
		return
	}
	response.Success(c, http.StatusOK, nil)
}

func parseAPIKeyID(c *gin.Context) (int64, bool) {
	id, err := strconv.ParseInt(c.Param("id"), 10, 64)
	if err != nil || id <= 0 {
		response.Error(c, http.StatusBadRequest, "invalid api key id")
		return 0, false
	}
	return id, true
}
