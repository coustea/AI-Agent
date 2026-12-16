// apikey.go 校验模型调用请求携带的用户级 API Key。
package middleware

import (
	"context"
	"errors"
	"net/http"
	"strings"

	"github.com/coustea/ModelGate/internal/logger"
	"github.com/coustea/ModelGate/internal/response"
	"github.com/coustea/ModelGate/internal/service"
	"github.com/gin-gonic/gin"
	"go.uber.org/zap"
)

// APIKeyAuth 校验 Bearer API Key，成功后把用户身份写入请求上下文。
func APIKeyAuth(validate func(context.Context, string) (service.Identity, error), baseLog *zap.Logger) gin.HandlerFunc {
	log := logger.Default(baseLog)
	return func(c *gin.Context) {
		key, ok := bearerToken(c)
		if !ok {
			return
		}
		identity, err := validate(c.Request.Context(), key)
		if err != nil {
			c.Abort()
			if errors.Is(err, service.ErrInvalidAPIKey) {
				response.Error(c, http.StatusUnauthorized, "Invalid API Key")
				return
			}
			log.Error("api key authentication failed", logger.RequestIDField(c.Request.Context()), zap.Error(err))
			response.Error(c, http.StatusInternalServerError, "Internal Server Error")
			return
		}
		setIdentity(c, identity)
		c.Next()
	}
}

// bearerToken 统一解析 Bearer 请求头，缺失或格式错误时终止请求。
func bearerToken(c *gin.Context) (string, bool) {
	authorization := c.GetHeader("Authorization")
	if authorization == "" {
		c.Abort()
		response.Error(c, http.StatusUnauthorized, "Missing Authorization header")
		return "", false
	}
	parts := strings.Fields(authorization)
	if len(parts) != 2 || !strings.EqualFold(parts[0], "Bearer") {
		c.Abort()
		response.Error(c, http.StatusUnauthorized, "Invalid Authorization header format")
		return "", false
	}
	return parts[1], true
}
